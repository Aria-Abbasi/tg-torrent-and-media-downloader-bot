"""Scheduler functions: link expiry, retention cleanup, disk alerts, wiring."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from db.models import DownloadRecord, LinkRecord, utcnow
from engine.disk import DiskGuard, DiskUsage
from scheduler.jobs import (
    DiskAlertTracker,
    build_scheduler,
    cleanup_completed_files,
    disk_watch,
    expire_links,
    run_scheduled_cleanup,
)


class FakeDisk:
    def __init__(self, levels: list[str], free: int = 0) -> None:
        self.levels = levels
        self.free = free
        self.min_free_bytes = 10 * 1024**3
        self.calls = 0

    def level(self) -> str:
        level = self.levels[min(self.calls, len(self.levels) - 1)]
        self.calls += 1
        return level

    def snapshot(self) -> DiskUsage:
        return DiskUsage(total=100 * 1024**3, used=100 * 1024**3 - self.free, free=self.free)


async def add_download(store, job_id: str, *, state="completed", file_path=None, finished=None):
    await store.downloads.create(
        DownloadRecord(
            id=job_id,
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/file.bin",
            kind="http_file",
            engine="aria2",
            title="Job",
            state=state,
            file_path=file_path,
            finished_at=finished,
        )
    )


async def test_expire_links_revokes_only_expired(store) -> None:
    await add_download(store, "schedjob0001")
    now = utcnow()
    await store.links.issue(
        LinkRecord(
            link_id="oldlink1234567890",
            download_id="schedjob0001",
            user_id=1001,
            expires_at=now - timedelta(minutes=1),
        )
    )
    await store.links.issue(
        LinkRecord(
            link_id="freshlink12345678",
            download_id="schedjob0001",
            user_id=1001,
            expires_at=now + timedelta(hours=1),
        )
    )
    assert await expire_links(store, now) == 1
    assert await expire_links(store, now) == 0
    assert (await store.links.get("oldlink1234567890")).revoked is True
    assert (await store.links.get("freshlink12345678")).revoked is False


async def test_cleanup_completed_files_removes_old_and_clears_path(settings, store, tmp_path) -> None:
    settings.download_dir.mkdir(exist_ok=True)
    old_path = settings.download_dir / "old.bin"
    old_path.write_bytes(b"x" * 64)
    active_path = settings.download_dir / "active.bin"
    active_path.write_bytes(b"y")
    await add_download(
        store,
        "cleanjob00001",
        file_path=str(old_path),
        finished=utcnow() - timedelta(days=5),
    )
    await add_download(store, "activejob0001", state="active", file_path=str(active_path))
    disk = DiskGuard(
        settings.download_dir,
        min_free_bytes=10 * 1024**3,
        usage_fn=lambda path: SimpleNamespace(total=100 * 1024**3, used=100 * 1024**3, free=0),
    )
    result = await cleanup_completed_files(store, disk, ttl_hours=24)
    assert [path.name for path in result.removed] == ["old.bin"]
    assert active_path.exists()
    record = await store.downloads.get("cleanjob00001")
    assert record.file_path is None


async def test_cleanup_dry_run_keeps_files(settings, store) -> None:
    settings.download_dir.mkdir(exist_ok=True)
    path = settings.download_dir / "keep.bin"
    path.write_bytes(b"x")
    await add_download(
        store, "cleandry00001", file_path=str(path), finished=utcnow() - timedelta(days=9)
    )
    disk = DiskGuard(
        settings.download_dir,
        min_free_bytes=10 * 1024**3,
        usage_fn=lambda path: SimpleNamespace(total=100 * 1024**3, used=100 * 1024**3, free=0),
    )
    result = await cleanup_completed_files(store, disk, ttl_hours=1, dry_run=True)
    assert result.removed
    assert path.exists()
    assert (await store.downloads.get("cleandry00001")).file_path is not None


async def test_disk_watch_alerts_once_per_transition() -> None:
    messages: list[str] = []

    async def notify(text: str) -> None:
        messages.append(text)

    disk = FakeDisk(["warn", "warn", "critical", "critical", "ok"])
    tracker = DiskAlertTracker()
    await disk_watch(disk, tracker, notify)
    await disk_watch(disk, tracker, notify)
    await disk_watch(disk, tracker, notify)
    await disk_watch(disk, tracker, notify)
    await disk_watch(disk, tracker, notify)
    assert len(messages) == 3
    assert "Warning" in messages[0]
    assert "CRITICAL" in messages[1]
    assert "recovered" in messages[2]


async def test_disk_watch_survives_notifier_failure() -> None:
    async def notify(text: str) -> None:
        raise RuntimeError("telegram down")

    disk = FakeDisk(["warn"])
    assert await disk_watch(disk, DiskAlertTracker(), notify) == "warn"


async def test_build_scheduler_registers_idempotent_jobs(settings, store) -> None:
    async def notify(text: str) -> None:
        return None

    disk = DiskGuard(
        settings.download_dir,
        usage_fn=lambda path: SimpleNamespace(total=1, used=0, free=1),
    )
    scheduler = build_scheduler(settings, store, disk, notify)
    assert scheduler.running is False
    jobs = {job.id: job for job in scheduler.get_jobs()}
    assert set(jobs) == {"expire-links", "cleanup-files", "disk-watch"}
    for job in jobs.values():
        assert job.max_instances == 1
        assert job.coalesce is True
        assert job.trigger is not None


async def test_async_scheduler_executes_a_due_job() -> None:
    calls: list[str] = []

    async def job() -> None:
        calls.append("ran")

    scheduler = AsyncIOScheduler(timezone="UTC")
    scheduler.start()
    try:
        scheduler.add_job(job, trigger="date", run_date=datetime.now(tz=UTC))
        for _ in range(100):
            if calls:
                break
            await asyncio.sleep(0.01)
    finally:
        scheduler.shutdown(wait=False)
    assert calls == ["ran"]


async def test_scheduled_cleanup_notifies_admins(settings, store) -> None:
    settings.download_dir.mkdir(exist_ok=True)
    path = settings.download_dir / "expired.bin"
    path.write_bytes(b"x" * 16)
    await add_download(
        store, "notifyclean01", file_path=str(path), finished=utcnow() - timedelta(days=4)
    )
    disk = DiskGuard(
        settings.download_dir,
        min_free_bytes=10 * 1024**3,
        usage_fn=lambda path: SimpleNamespace(total=100 * 1024**3, used=100 * 1024**3, free=0),
    )
    messages: list[str] = []

    async def notify(text: str) -> None:
        messages.append(text)

    result = await run_scheduled_cleanup(store, disk, notify, ttl_hours=24)
    assert len(result.removed) == 1
    assert messages and "Retention cleanup removed 1" in messages[0]
    assert not path.exists()
