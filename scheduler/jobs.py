"""APScheduler jobs and shared retention coordination."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import Settings
from db.models import DownloadRecord, utcnow
from db.store import Database
from engine.disk import CleanupCandidate, CleanupResult, DiskGuard, DiskLevel
from engine.progress import format_bytes

logger = logging.getLogger(__name__)

Notifier = Callable[[str], Awaitable[None]]


class DiskAlertTracker:
    """Send one alert per threshold change, plus a recovery notice."""

    def __init__(self) -> None:
        self._last: DiskLevel = "ok"

    @property
    def last(self) -> DiskLevel:
        return self._last

    def observe(self, level: DiskLevel) -> DiskLevel | None:
        if level == self._last:
            return None
        previous = self._last
        self._last = level
        if level == "ok" and previous != "ok":
            return "ok"
        if level in {"warn", "critical"}:
            return level
        return None


def _candidate(record: DownloadRecord) -> CleanupCandidate | None:
    if not record.file_path:
        return None
    path = Path(record.file_path)
    try:
        size = path.stat().st_size
    except OSError:
        return None
    return CleanupCandidate(
        job_id=record.id,
        path=path,
        size=size,
        completed_at=record.finished_at or record.updated_at,
    )


async def cleanup_completed_files(
    store: Database,
    disk: DiskGuard,
    *,
    ttl_hours: int,
    active_job_ids: tuple[str, ...] = (),
    dry_run: bool = False,
    now: datetime | None = None,
) -> CleanupResult:
    """Remove completed files older than the retention window."""

    moment = now or utcnow()
    cutoff = moment - timedelta(hours=ttl_hours)
    records = await store.downloads.list_completed_before(cutoff)
    active = list(await store.downloads.list_active())
    active_paths = {
        Path(record.file_path).resolve()
        for record in active
        if record.file_path
    }
    candidates = [
        candidate
        for candidate in map(_candidate, records)
        if candidate is not None and candidate.path.resolve() not in active_paths
    ]
    result = disk.cleanup(
        candidates,
        active_job_ids=tuple(active_job_ids) + tuple(record.id for record in active),
        dry_run=dry_run,
        now=moment,
    )
    if not dry_run:
        by_path = {Path(record.file_path).resolve(): record for record in records if record.file_path}
        for removed in result.removed:
            record = by_path.get(Path(removed).resolve())
            if record is not None:
                await store.downloads.clear_file_path(record.id)
    return result


async def run_scheduled_cleanup(
    store: Database,
    disk: DiskGuard,
    notify: Notifier,
    ttl_hours: int,
) -> CleanupResult:
    """Run retention cleanup and tell the admins what was removed."""

    result = await cleanup_completed_files(store, disk, ttl_hours=ttl_hours)
    if result.removed:
        message = (
            f"Retention cleanup removed {len(result.removed)} completed file(s), "
            f"freeing {format_bytes(result.bytes_freed)}. Active downloads were skipped."
        )
        try:
            await notify(message)
        except Exception:
            logger.warning("cleanup notice delivery failed", exc_info=True)
    return result


async def expire_links(store: Database, now: datetime | None = None) -> int:
    """Revoke signed links whose expiry has passed."""

    return await store.links.revoke_expired(now or utcnow())


async def disk_watch(disk: DiskGuard, tracker: DiskAlertTracker, notify: Notifier) -> DiskLevel:
    """Check disk pressure and notify once per threshold transition."""

    level = disk.level()
    changed = tracker.observe(level)
    if changed is not None:
        usage = disk.snapshot()
        if changed == "ok":
            message = (
                f"Disk space recovered: {format_bytes(usage.free)} free "
                f"({usage.free_percent:.1f}%)."
            )
        else:
            prefix = "CRITICAL" if changed == "critical" else "Warning"
            message = (
                f"{prefix}: only {format_bytes(usage.free)} free "
                f"({usage.free_percent:.1f}%). New downloads are blocked when free space "
                f"drops below {format_bytes(disk.min_free_bytes)}."
            )
        try:
            await notify(message)
        except Exception:
            logger.warning("disk alert delivery failed", exc_info=True)
    return level


def build_scheduler(
    settings: Settings,
    store: Database,
    disk: DiskGuard,
    notify: Notifier,
) -> AsyncIOScheduler:
    """Create (but do not start) the background scheduler."""

    scheduler = AsyncIOScheduler(timezone=settings.scheduler_timezone)
    tracker = DiskAlertTracker()
    maintenance_minutes = max(5, int(settings.cleanup_interval_minutes))
    scheduler.add_job(
        expire_links,
        trigger=IntervalTrigger(minutes=maintenance_minutes),
        args=[store],
        id="expire-links",
        name="Revoke expired temporary links",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    scheduler.add_job(
        run_scheduled_cleanup,
        trigger=IntervalTrigger(minutes=maintenance_minutes),
        args=[store, disk, notify],
        kwargs={"ttl_hours": settings.cleanup_ttl_hours},
        id="cleanup-files",
        name="Remove expired completed downloads",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=600,
    )
    scheduler.add_job(
        disk_watch,
        trigger=IntervalTrigger(minutes=max(5, maintenance_minutes // 2)),
        args=[disk, tracker, notify],
        id="disk-watch",
        name="Warn about low disk space",
        replace_existing=True,
        coalesce=True,
        max_instances=1,
        misfire_grace_time=300,
    )
    return scheduler


def scheduler_timezone(settings: Settings) -> datetime:
    """Return now in the configured scheduler timezone (validation helper)."""

    from zoneinfo import ZoneInfo

    return datetime.now(tz=ZoneInfo(settings.scheduler_timezone)).astimezone(UTC)
