"""Disk preflight thresholds and conservative cleanup."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from engine.disk import (
    CleanupCandidate,
    DiskGuard,
    DiskUsage,
    is_within_root,
)


def guard_with_usage(tmp_path, *, total=100, free=50):
    return DiskGuard(
        tmp_path,
        min_free_bytes=10,
        min_free_after_bytes=5,
        warn_percent=10,
        critical_percent=5,
        usage_fn=lambda path: SimpleNamespace(total=total, used=total - free, free=free),
    )


def test_snapshot_and_level_thresholds(tmp_path) -> None:
    guard = guard_with_usage(tmp_path, total=1000, free=80)
    usage = guard.snapshot()
    assert usage == DiskUsage(total=1000, used=920, free=80)
    assert usage.free_percent == 8.0
    assert guard.level(usage) == "warn"
    guard_free_5 = guard_with_usage(tmp_path, total=1000, free=50)
    assert guard_free_5.level() == "critical"
    guard_free_20 = guard_with_usage(tmp_path, total=1000, free=200)
    assert guard_free_20.level() == "ok"


def test_preflight_blocks_below_min_free(tmp_path) -> None:
    guard = guard_with_usage(tmp_path, free=5)
    decision = guard.preflight(0)
    assert decision.allowed is False
    assert "MIN_FREE_GB" in decision.short_reason


def test_preflight_blocks_when_reserve_would_be_breached(tmp_path) -> None:
    guard = guard_with_usage(tmp_path, free=50)
    decision = guard.preflight(46)
    assert decision.allowed is False
    assert "MiB free" in decision.short_reason


def test_preflight_allows_safe_downloads(tmp_path) -> None:
    guard = guard_with_usage(tmp_path, free=50)
    decision = guard.preflight(10)
    assert decision.allowed is True
    assert decision.reason is None


def test_cleanup_removes_oldest_until_target(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    old = root / "old.bin"
    newer = root / "newer.bin"
    old.write_bytes(b"a" * 100)
    newer.write_bytes(b"b" * 100)
    guard = DiskGuard(
        root,
        usage_fn=lambda path: SimpleNamespace(total=1000, used=500, free=100),
    )
    now = datetime.now(tz=UTC)
    result = guard.cleanup(
        [
            CleanupCandidate("old", old, 100, now - timedelta(hours=5)),
            CleanupCandidate("new", newer, 100, now - timedelta(hours=2)),
        ],
        target_free_bytes=200,
        now=now,
    )
    assert [path.name for path in result.removed] == ["old.bin"]
    assert result.bytes_freed == 100
    assert not old.exists()
    assert newer.exists()


def test_cleanup_skips_active_outside_and_dry_run(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    active = root / "active.bin"
    active.write_bytes(b"x" * 10)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"y" * 10)
    dry = root / "dry.bin"
    dry.write_bytes(b"z" * 10)
    guard = DiskGuard(root, usage_fn=lambda path: SimpleNamespace(total=100, used=90, free=10))
    now = datetime.now(tz=UTC)
    result = guard.cleanup(
        [
            CleanupCandidate("active", active, 10, now - timedelta(hours=3)),
            CleanupCandidate("outside", outside, 10, now - timedelta(hours=4)),
            CleanupCandidate("dry", dry, 10, now - timedelta(hours=5)),
        ],
        target_free_bytes=100,
        active_job_ids=("active",),
        dry_run=True,
        now=now,
    )
    assert dry.exists()
    assert active.exists()
    assert outside.exists()
    assert result.dry_run is True
    assert result.bytes_freed == 10
    assert [path.name for path in result.removed] == ["dry.bin"]


def test_cleanup_respects_min_age(tmp_path) -> None:
    root = tmp_path / "downloads"
    root.mkdir()
    fresh = root / "fresh.bin"
    fresh.write_bytes(b"x")
    guard = DiskGuard(root, usage_fn=lambda path: SimpleNamespace(total=100, used=99, free=1))
    now = datetime.now(tz=UTC)
    result = guard.cleanup(
        [CleanupCandidate("fresh", fresh, 1, now - timedelta(minutes=5))],
        target_free_bytes=100,
        min_age=timedelta(hours=1),
        now=now,
    )
    assert result.removed == []
    assert fresh.exists()


def test_is_within_root_rejects_symlink_escape(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    link = root / "link.txt"
    link.symlink_to(outside)
    assert is_within_root(root / "child.txt", root)
    assert not is_within_root(link, root)


def test_disk_guard_validates_thresholds(tmp_path) -> None:
    with pytest.raises(ValueError):
        DiskGuard(tmp_path, min_free_bytes=-1)
    with pytest.raises(ValueError):
        DiskGuard(tmp_path, warn_percent=5, critical_percent=10)
