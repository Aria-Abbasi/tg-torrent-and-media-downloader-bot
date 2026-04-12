"""Repository layer: parameterized SQL and transactional state changes."""

from __future__ import annotations

from collections.abc import Iterable
from enum import StrEnum
from typing import Any

from db.models import (
    TERMINAL_STATES,
    DownloadRecord,
    DownloadState,
    LinkRecord,
    parse_iso,
    to_iso,
    utcnow,
)
from db.store import Database

DOWNLOAD_COLUMNS = (
    "id",
    "user_id",
    "chat_id",
    "message_id",
    "source_url",
    "kind",
    "engine",
    "title",
    "format_key",
    "format_label",
    "state",
    "engine_gid",
    "total_bytes",
    "completed_bytes",
    "speed_bps",
    "connections",
    "file_path",
    "error",
    "created_at",
    "updated_at",
    "started_at",
    "finished_at",
)

_UPDATABLE_DOWNLOAD_FIELDS = frozenset(DOWNLOAD_COLUMNS) - {"id", "created_at"}


def _download_values(record: DownloadRecord) -> tuple[Any, ...]:
    return (
        record.id,
        record.user_id,
        record.chat_id,
        record.message_id,
        record.source_url,
        record.kind,
        record.engine,
        record.title,
        record.format_key,
        record.format_label,
        str(record.state),
        record.engine_gid,
        record.total_bytes,
        record.completed_bytes,
        record.speed_bps,
        record.connections,
        record.file_path,
        record.error,
        to_iso(record.created_at),
        to_iso(record.updated_at),
        to_iso(record.started_at),
        to_iso(record.finished_at),
    )


class DownloadRepository:
    """CRUD and lifecycle queries for download jobs."""

    def __init__(self, database: Database) -> None:
        self.db = database

    async def create(self, record: DownloadRecord) -> DownloadRecord:
        value_marks = ", ".join("?" for _ in DOWNLOAD_COLUMNS)
        await self.db.execute(
            f"INSERT INTO downloads ({', '.join(DOWNLOAD_COLUMNS)}) VALUES ({value_marks})",
            _download_values(record),
        )
        stored = await self.get(record.id)
        if stored is None:
            raise RuntimeError("download row disappeared immediately after insert")
        return stored

    async def get(self, job_id: str) -> DownloadRecord | None:
        row = await self.db.fetch_one("SELECT * FROM downloads WHERE id = ?", (job_id,))
        return DownloadRecord.from_row(row) if row else None

    async def get_for_user(self, job_id: str, user_id: int) -> DownloadRecord | None:
        row = await self.db.fetch_one(
            "SELECT * FROM downloads WHERE id = ? AND user_id = ?", (job_id, user_id)
        )
        return DownloadRecord.from_row(row) if row else None

    async def update(self, job_id: str, **fields: Any) -> bool:
        unknown = set(fields) - _UPDATABLE_DOWNLOAD_FIELDS
        if unknown:
            raise ValueError(f"unknown download fields: {sorted(unknown)}")
        if not fields:
            return False
        updates = dict(fields)
        updates["updated_at"] = to_iso(utcnow())
        assignments = ", ".join(f"{name} = ?" for name in updates)
        values = [updates[name] for name in updates]
        rowcount = await self.db.execute(
            f"UPDATE downloads SET {assignments} WHERE id = ?", (*values, job_id)
        )
        return rowcount > 0

    async def set_state(
        self,
        job_id: str,
        state: DownloadState | str,
        *,
        error: str | None = None,
        file_path: str | None = None,
        clear_error: bool = False,
    ) -> bool:
        value = str(state)
        if value not in {member.value for member in DownloadState}:
            raise ValueError(f"invalid download state: {value}")
        now = to_iso(utcnow())
        fields: dict[str, Any] = {"state": value}
        if value in TERMINAL_STATES:
            fields["finished_at"] = now
        if error is not None:
            fields["error"] = error[:2000]
        elif clear_error:
            fields["error"] = None
        if file_path is not None:
            fields["file_path"] = file_path
        updated = await self.update(job_id, **fields)
        if value == DownloadState.ACTIVE:
            await self.db.execute(
                "UPDATE downloads SET started_at = ? WHERE id = ? AND started_at IS NULL",
                (now, job_id),
            )
        return updated

    async def set_progress(
        self,
        job_id: str,
        *,
        total_bytes: int | None = None,
        completed_bytes: int | None = None,
        speed_bps: int | None = None,
        connections: int | None = None,
    ) -> bool:
        fields: dict[str, Any] = {}
        if total_bytes is not None:
            fields["total_bytes"] = max(0, int(total_bytes))
        if completed_bytes is not None:
            fields["completed_bytes"] = max(0, int(completed_bytes))
        if speed_bps is not None:
            fields["speed_bps"] = max(0, int(speed_bps))
        if connections is not None:
            fields["connections"] = max(0, int(connections))
        if not fields:
            return False
        return await self.update(job_id, **fields)

    async def set_message_id(self, job_id: str, message_id: int) -> bool:
        return await self.update(job_id, message_id=message_id)

    async def set_engine_gid(self, job_id: str, engine_gid: str) -> bool:
        return await self.update(job_id, engine_gid=engine_gid)

    async def set_file_path(self, job_id: str, file_path: str | None) -> bool:
        return await self.update(job_id, file_path=file_path)

    async def list_for_user(
        self,
        user_id: int,
        *,
        states: Iterable[DownloadState | str] | None = None,
        limit: int = 5,
        offset: int = 0,
    ) -> list[DownloadRecord]:
        if limit < 1 or limit > 50:
            raise ValueError("limit must be between 1 and 50")
        if offset < 0:
            raise ValueError("offset must not be negative")
        sql = "SELECT * FROM downloads WHERE user_id = ?"
        params: list[Any] = [user_id]
        state_values = [str(value) for value in states] if states else []
        if state_values:
            sql += f" AND state IN ({', '.join('?' for _ in state_values)})"
            params.extend(state_values)
        sql += " ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?"
        params.extend([limit, offset])
        rows = await self.db.fetch_all(sql, tuple(params))
        return [DownloadRecord.from_row(row) for row in rows]

    async def count_for_user(
        self, user_id: int, *, states: Iterable[DownloadState | str] | None = None
    ) -> int:
        sql = "SELECT COUNT(*) FROM downloads WHERE user_id = ?"
        params: list[Any] = [user_id]
        state_values = [str(value) for value in states] if states else []
        if state_values:
            sql += f" AND state IN ({', '.join('?' for _ in state_values)})"
            params.extend(state_values)
        return await self.db.count(sql, tuple(params))

    async def list_active(self, limit: int = 100) -> list[DownloadRecord]:
        rows = await self.db.fetch_all(
            "SELECT * FROM downloads WHERE state IN ('queued', 'active', 'paused') "
            "ORDER BY created_at ASC LIMIT ?",
            (limit,),
        )
        return [DownloadRecord.from_row(row) for row in rows]

    async def list_completed_before(
        self, cutoff: Any, limit: int = 200
    ) -> list[DownloadRecord]:
        cutoff_iso = to_iso(cutoff)
        rows = await self.db.fetch_all(
            "SELECT * FROM downloads WHERE state = 'completed' AND finished_at IS NOT NULL "
            "AND finished_at <= ? ORDER BY finished_at ASC LIMIT ?",
            (cutoff_iso, limit),
        )
        return [DownloadRecord.from_row(row) for row in rows]

    async def mark_interrupted(self) -> int:
        """Preserve resumable aria2 jobs and fail media jobs that cannot resume."""

        now = to_iso(utcnow())
        paused = await self.db.execute(
            "UPDATE downloads SET state = 'paused', error = ?, updated_at = ? "
            "WHERE state IN ('queued', 'active') AND engine = 'aria2'",
            ("paused after restart", now),
        )
        failed = await self.db.execute(
            "UPDATE downloads SET state = 'failed', error = ?, finished_at = ?, updated_at = ? "
            "WHERE state IN ('queued', 'active') AND engine = 'ytdlp'",
            ("interrupted by restart; media downloads must be started again", now, now),
        )
        return paused + failed

    async def clear_file_path(self, job_id: str) -> bool:
        return await self.db.execute(
            "UPDATE downloads SET file_path = NULL, updated_at = ? WHERE id = ?",
            (to_iso(utcnow()), job_id),
        ) > 0

    async def stats(self) -> dict[str, int]:
        rows = await self.db.fetch_all("SELECT state, COUNT(*) AS total FROM downloads GROUP BY state")
        counts = {member.value: 0 for member in DownloadState}
        for row in rows:
            counts[row["state"]] = int(row["total"])
        return counts


class LinkConsumeStatus(StrEnum):
    OK = "ok"
    NOT_FOUND = "not_found"
    EXPIRED = "expired"
    EXHAUSTED = "exhausted"
    REVOKED = "revoked"


class ConsumeOutcome:
    def __init__(self, status: LinkConsumeStatus, record: LinkRecord | None = None) -> None:
        self.status = status
        self.record = record

    @property
    def allowed(self) -> bool:
        return self.status is LinkConsumeStatus.OK


class LinkRepository:
    """Tracks signed-link nonces, usage, expiry, and revocation."""

    def __init__(self, database: Database) -> None:
        self.db = database

    async def issue(self, record: LinkRecord) -> LinkRecord:
        await self.db.execute(
            "INSERT INTO download_links "
            "(link_id, download_id, user_id, expires_at, max_uses, uses, revoked, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                record.link_id,
                record.download_id,
                record.user_id,
                to_iso(record.expires_at),
                record.max_uses,
                record.uses,
                int(record.revoked),
                to_iso(record.created_at),
            ),
        )
        return record

    async def get(self, link_id: str) -> LinkRecord | None:
        row = await self.db.fetch_one(
            "SELECT * FROM download_links WHERE link_id = ?", (link_id,)
        )
        return LinkRecord.from_row(row) if row else None

    async def consume(self, link_id: str, now: Any = None) -> ConsumeOutcome:
        """Atomically validate a link and increment its use counter."""

        moment = now or utcnow()
        async with self.db.transaction() as connection:
            cursor = await connection.execute(
                "SELECT * FROM download_links WHERE link_id = ?", (link_id,)
            )
            row = await cursor.fetchone()
            await cursor.close()
            if row is None:
                return ConsumeOutcome(LinkConsumeStatus.NOT_FOUND)
            record = LinkRecord.from_row(row)
            if record.revoked:
                return ConsumeOutcome(LinkConsumeStatus.REVOKED, record)
            expires = parse_iso(row["expires_at"])
            if expires is None or expires <= moment:
                return ConsumeOutcome(LinkConsumeStatus.EXPIRED, record)
            if record.uses >= record.max_uses:
                return ConsumeOutcome(LinkConsumeStatus.EXHAUSTED, record)
            cursor = await connection.execute(
                "UPDATE download_links SET uses = uses + 1 WHERE link_id = ? AND uses = ?",
                (link_id, record.uses),
            )
            if cursor.rowcount != 1:
                await cursor.close()
                return ConsumeOutcome(LinkConsumeStatus.EXHAUSTED, record)
            await cursor.close()
        record.uses += 1
        return ConsumeOutcome(LinkConsumeStatus.OK, record)

    async def revoke(self, link_id: str) -> bool:
        return await self.db.execute(
            "UPDATE download_links SET revoked = 1 WHERE link_id = ?", (link_id,)
        ) > 0

    async def revoke_for_download(self, download_id: str) -> int:
        return await self.db.execute(
            "UPDATE download_links SET revoked = 1 WHERE download_id = ? AND revoked = 0",
            (download_id,),
        )

    async def revoke_expired(self, now: Any = None) -> int:
        moment = to_iso(now or utcnow())
        return await self.db.execute(
            "UPDATE download_links SET revoked = 1 WHERE revoked = 0 AND expires_at <= ?",
            (moment,),
        )
