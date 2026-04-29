"""SQLite schema, repositories, pagination, restart state, and link accounting."""

from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from db.models import DownloadRecord, DownloadState, LinkRecord, to_iso, utcnow
from db.repositories import LinkConsumeStatus
from db.store import Database


async def test_schema_initialization_is_idempotent_and_wal(store: Database) -> None:
    assert await store.schema_version() == 1
    await store.initialize()
    assert await store.schema_version() == 1
    row = await store.fetch_one("PRAGMA journal_mode")
    assert row is not None
    assert str(row[0]).lower() == "wal"
    row = await store.fetch_one("PRAGMA foreign_keys")
    assert int(row[0]) == 1


async def test_download_create_read_and_progress(store: Database) -> None:
    record = DownloadRecord(
        id="job000000001",
        user_id=1001,
        chat_id=1001,
        source_url="https://example.com/file.zip",
        kind="http_file",
        engine="aria2",
        title="File",
        engine_gid="0123456789abcdef",
    )
    stored = await store.downloads.create(record)
    assert stored.id == record.id
    assert stored.state == DownloadState.QUEUED
    await store.downloads.set_progress(
        record.id, total_bytes=1000, completed_bytes=400, speed_bps=100, connections=4
    )
    await store.downloads.set_state(record.id, DownloadState.ACTIVE)
    active = await store.downloads.get(record.id)
    assert active is not None
    assert active.percent == 40.0
    assert active.speed_bps == 100
    assert active.started_at is not None
    await store.downloads.set_state(
        record.id, DownloadState.COMPLETED, file_path="/data/file.zip"
    )
    completed = await store.downloads.get(record.id)
    assert completed is not None
    assert completed.state == "completed"
    assert completed.is_terminal is True
    assert completed.finished_at is not None
    assert completed.file_path == "/data/file.zip"


async def test_ownership_queries_do_not_leak(store: Database) -> None:
    await store.downloads.create(
        DownloadRecord(
            id="ownedjob0001",
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/a",
            kind="http_file",
            engine="aria2",
            title="A",
        )
    )
    assert await store.downloads.get_for_user("ownedjob0001", 1001) is not None
    assert await store.downloads.get_for_user("ownedjob0001", 1002) is None


async def test_pagination_is_stable_and_user_scoped(store: Database) -> None:
    for index in range(7):
        await store.downloads.create(
            DownloadRecord(
                id=f"user1job{index:04d}",
                user_id=1001,
                chat_id=1001,
                source_url=f"https://example.com/{index}",
                kind="http_file",
                engine="aria2",
                title=f"Job {index}",
            )
        )
    await store.downloads.create(
        DownloadRecord(
            id="user2job0000",
            user_id=1002,
            chat_id=1002,
            source_url="https://example.com/other",
            kind="http_file",
            engine="aria2",
            title="Other",
        )
    )
    first_page = await store.downloads.list_for_user(1001, limit=5, offset=0)
    second_page = await store.downloads.list_for_user(1001, limit=5, offset=5)
    assert len(first_page) == 5
    assert len(second_page) == 2
    assert {record.user_id for record in first_page + second_page} == {1001}
    assert await store.downloads.count_for_user(1001) == 7
    with pytest.raises(ValueError):
        await store.downloads.list_for_user(1001, limit=0)
    with pytest.raises(ValueError):
        await store.downloads.list_for_user(1001, offset=-1)


async def test_unknown_fields_and_invalid_state_are_rejected(store: Database) -> None:
    await store.downloads.create(
        DownloadRecord(
            id="fieldjob0001",
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/a",
            kind="http_file",
            engine="aria2",
            title="A",
        )
    )
    with pytest.raises(ValueError):
        await store.downloads.update("fieldjob0001", evil="x")
    with pytest.raises(ValueError):
        await store.downloads.set_state("fieldjob0001", "exploded")


async def test_mark_interrupted_pauses_inflight_jobs(store: Database) -> None:
    for job_id, state in (("activejob001", "active"), ("queuedjob001", "queued"),
                          ("donejob00001", "completed")):
        await store.downloads.create(
            DownloadRecord(
                id=job_id,
                user_id=1001,
                chat_id=1001,
                source_url="https://example.com/a",
                kind="http_file",
                engine="aria2",
                title="A",
                state=state,
            )
        )
    await store.downloads.create(
        DownloadRecord(
            id="mediajob0001",
            user_id=1001,
            chat_id=1001,
            source_url="https://youtube.com/watch?v=1",
            kind="media",
            engine="ytdlp",
            title="Media",
            state="active",
        )
    )
    changed = await store.downloads.mark_interrupted()
    assert changed == 3
    assert (await store.downloads.get("activejob001")).state == "paused"
    assert (await store.downloads.get("queuedjob001")).state == "paused"
    assert (await store.downloads.get("donejob00001")).state == "completed"
    media = await store.downloads.get("mediajob0001")
    assert media.state == "failed"
    assert "must be started again" in media.error


async def test_started_at_is_preserved_across_active_updates(store: Database) -> None:
    record = DownloadRecord(
        id="startedjob01",
        user_id=1001,
        chat_id=1001,
        source_url="https://example.com/a",
        kind="http_file",
        engine="aria2",
        title="A",
    )
    await store.downloads.create(record)
    earlier = utcnow() - timedelta(hours=2)
    await store.downloads.update(record.id, started_at=to_iso(earlier))
    await store.downloads.set_state(record.id, DownloadState.ACTIVE)
    await store.downloads.set_state(record.id, DownloadState.ACTIVE)
    stored = await store.downloads.get(record.id)
    assert stored.started_at == earlier.replace(microsecond=0)


async def test_signed_link_consume_expiry_and_revocation(store: Database) -> None:
    await store.downloads.create(
        DownloadRecord(
            id="linkjob00001",
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/a",
            kind="http_file",
            engine="aria2",
            title="A",
        )
    )
    now = utcnow()
    record = await store.links.issue(
        LinkRecord(
            link_id="token-one-1234567890",
            download_id="linkjob00001",
            user_id=1001,
            expires_at=now + timedelta(hours=1),
            max_uses=1,
        )
    )
    assert record.uses == 0
    first = await store.links.consume(record.link_id, now)
    assert first.status is LinkConsumeStatus.OK
    second = await store.links.consume(record.link_id, now)
    assert second.status is LinkConsumeStatus.EXHAUSTED
    stored = await store.links.get(record.link_id)
    assert stored is not None and stored.uses == 1
    await store.links.revoke(record.link_id)
    third = await store.links.consume(record.link_id, now + timedelta(hours=2))
    assert third.status is LinkConsumeStatus.REVOKED


async def test_expired_link_and_bulk_revocation(store: Database) -> None:
    await store.downloads.create(
        DownloadRecord(
            id="expirejob001",
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/a",
            kind="http_file",
            engine="aria2",
            title="A",
        )
    )
    now = utcnow()
    await store.links.issue(
        LinkRecord(
            link_id="expiredtok12345678",
            download_id="expirejob001",
            user_id=1001,
            expires_at=now - timedelta(seconds=1),
            max_uses=3,
        )
    )
    outcome = await store.links.consume("expiredtok12345678", now)
    assert outcome.status is LinkConsumeStatus.EXPIRED
    assert await store.links.revoke_expired(now) == 1
    assert await store.links.revoke_expired(now) == 0


async def test_transaction_rolls_back_on_error(store: Database) -> None:
    await store.downloads.create(
        DownloadRecord(
            id="rollback0001",
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/a",
            kind="http_file",
            engine="aria2",
            title="A",
        )
    )
    with pytest.raises(sqlite3.IntegrityError):
        async with store.transaction() as connection:
            await connection.execute(
                "INSERT INTO downloads (id, user_id, chat_id, source_url, kind, engine, title, "
                "state, total_bytes, completed_bytes, speed_bps, connections, created_at, updated_at) "
                "VALUES ('rollback0001', 1001, 1001, 'https://example.com/a', 'http_file', "
                "'aria2', 'duplicate', 'queued', 0, 0, 0, 0, 'x', 'x')"
            )
    assert await store.downloads.count_for_user(1001) == 1


async def test_completed_before_cutoff(store: Database) -> None:
    old = utcnow() - timedelta(days=5)
    for job_id, finished in (("oldjob000001", old), ("newjob000001", utcnow())):
        await store.downloads.create(
            DownloadRecord(
                id=job_id,
                user_id=1001,
                chat_id=1001,
                source_url="https://example.com/a",
                kind="http_file",
                engine="aria2",
                title="A",
                state="completed",
                finished_at=finished,
            )
        )
    records = await store.downloads.list_completed_before(utcnow() - timedelta(days=1))
    assert [record.id for record in records] == ["oldjob000001"]
