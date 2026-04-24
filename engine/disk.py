"""Disk space preflight checks and conservative cleanup policy."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal

DiskLevel = Literal["ok", "warn", "critical"]


class DiskError(RuntimeError):
    """Raised when a path cannot be inspected safely."""


@dataclass(frozen=True, slots=True)
class DiskUsage:
    total: int
    used: int
    free: int

    @property
    def free_percent(self) -> float:
        if self.total <= 0:
            return 0.0
        return max(0.0, min(100.0, self.free / self.total * 100.0))


@dataclass(frozen=True, slots=True)
class DiskDecision:
    allowed: bool
    reason: str | None
    usage: DiskUsage
    required_bytes: int

    @property
    def short_reason(self) -> str:
        if self.reason:
            return self.reason
        return "Enough disk space is available."


@dataclass(slots=True)
class CleanupCandidate:
    """A completed file that may be removed by an explicit cleanup pass."""

    job_id: str
    path: Path
    size: int
    completed_at: datetime


@dataclass(slots=True)
class CleanupResult:
    removed: list[Path] = field(default_factory=list)
    skipped: list[Path] = field(default_factory=list)
    bytes_freed: int = 0
    dry_run: bool = False

    @property
    def removed_count(self) -> int:
        return len(self.removed)


def is_within_root(path: Path, root: Path) -> bool:
    """Return True when path resolves inside root (symlink escape included)."""

    try:
        resolved = Path(path).resolve(strict=False)
        root_resolved = Path(root).resolve(strict=False)
    except OSError:
        return False
    return resolved == root_resolved or resolved.is_relative_to(root_resolved)


class DiskGuard:
    """Inspect disk usage, warn at thresholds, and block unsafe downloads."""

    def __init__(
        self,
        root: Path | str,
        *,
        min_free_bytes: int = 0,
        min_free_after_bytes: int = 0,
        warn_percent: float = 10.0,
        critical_percent: float = 5.0,
        usage_fn: Callable[[str | Path], object] = shutil.disk_usage,
    ) -> None:
        if min_free_bytes < 0 or min_free_after_bytes < 0:
            raise ValueError("disk thresholds must not be negative")
        if not 0 <= critical_percent <= warn_percent <= 100:
            raise ValueError("expected 0 <= critical <= warn <= 100")
        self.root = Path(root)
        self.min_free_bytes = int(min_free_bytes)
        self.min_free_after_bytes = int(min_free_after_bytes)
        self.warn_percent = float(warn_percent)
        self.critical_percent = float(critical_percent)
        self._usage_fn = usage_fn

    def snapshot(self) -> DiskUsage:
        try:
            usage = self._usage_fn(self.root)
        except OSError as exc:
            raise DiskError(f"cannot read disk usage for {self.root}: {exc}") from exc
        return DiskUsage(total=int(usage.total), used=int(usage.used), free=int(usage.free))

    def level(self, usage: DiskUsage | None = None) -> DiskLevel:
        current = usage or self.snapshot()
        percent = current.free_percent
        if percent <= self.critical_percent:
            return "critical"
        if percent <= self.warn_percent:
            return "warn"
        return "ok"

    def preflight(self, expected_bytes: int = 0) -> DiskDecision:
        if expected_bytes < 0:
            raise ValueError("expected_bytes must not be negative")
        usage = self.snapshot()
        if usage.free <= self.min_free_bytes:
            return DiskDecision(
                False,
                (
                    f"Only {usage.free / 1024**3:.1f} GiB is free; "
                    f"MIN_FREE_GB={self.min_free_bytes / 1024**3:.1f} blocks new downloads."
                ),
                usage,
                expected_bytes,
            )
        if usage.free - expected_bytes < self.min_free_after_bytes:
            return DiskDecision(
                False,
                (
                    "This download would leave less than "
                    f"{self.min_free_after_bytes / 1024**2:.0f} MiB free. "
                    "Free space or lower MIN_FREE_AFTER_BYTES."
                ),
                usage,
                expected_bytes,
            )
        return DiskDecision(True, None, usage, expected_bytes)

    def cleanup(
        self,
        candidates: Iterable[CleanupCandidate],
        *,
        target_free_bytes: int | None = None,
        active_job_ids: Iterable[str] = (),
        min_age: timedelta = timedelta(0),
        now: datetime | None = None,
        dry_run: bool = False,
    ) -> CleanupResult:
        """Remove oldest completed files until the target free space is reached.

        Active jobs, paths outside the download root, symlink escapes, and files
        younger than min_age are never touched.
        """

        target = self.min_free_bytes if target_free_bytes is None else target_free_bytes
        active = set(active_job_ids)
        moment = now or datetime.now().astimezone()
        result = CleanupResult(dry_run=dry_run)
        try:
            free = self.snapshot().free
        except DiskError:
            raise
        ordered = sorted(candidates, key=lambda item: item.completed_at)
        for candidate in ordered:
            if free >= target:
                break
            path = Path(candidate.path)
            if candidate.job_id in active:
                result.skipped.append(path)
                continue
            if candidate.completed_at + min_age > moment:
                result.skipped.append(path)
                continue
            if not is_within_root(path, self.root):
                result.skipped.append(path)
                continue
            try:
                stat = path.lstat()
            except OSError:
                result.skipped.append(path)
                continue
            if not path.is_file() or path.is_symlink() and not is_within_root(path, self.root):
                result.skipped.append(path)
                continue
            size = int(candidate.size or stat.st_size)
            if not dry_run:
                try:
                    path.unlink()
                except OSError:
                    result.skipped.append(path)
                    continue
            result.removed.append(path)
            result.bytes_freed += size
            free += size
        return result
