"""Domain models shared by persistence, engines, bot, and web layers."""

from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import UTC, datetime
from enum import StrEnum


class StoreError(RuntimeError):
    """Raised for persistence failures that callers must handle."""


class DownloadState(StrEnum):
    QUEUED = "queued"
    ACTIVE = "active"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in {
            DownloadState.COMPLETED,
            DownloadState.FAILED,
            DownloadState.CANCELLED,
        }


class EngineKind(StrEnum):
    ARIA2 = "aria2"
    YTDLP = "ytdlp"


TERMINAL_STATES: frozenset[str] = frozenset(
    {DownloadState.COMPLETED, DownloadState.FAILED, DownloadState.CANCELLED}
)


def utcnow() -> datetime:
    """Return the current timezone-aware UTC timestamp."""

    return datetime.now(tz=UTC)


def to_iso(value: datetime | None) -> str | None:
    """Serialize a datetime as a stable, sortable UTC ISO-8601 string."""

    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="seconds")


def parse_iso(value: str | None) -> datetime | None:
    """Parse an ISO timestamp produced by :func:`to_iso`."""

    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


@dataclass(slots=True)
class DownloadRecord:
    """A single download job, mirroring one row in the downloads table."""

    id: str
    user_id: int
    chat_id: int
    source_url: str
    kind: str
    engine: str
    title: str
    state: str = DownloadState.QUEUED
    message_id: int | None = None
    format_key: str | None = None
    format_label: str | None = None
    engine_gid: str | None = None
    total_bytes: int = 0
    completed_bytes: int = 0
    speed_bps: int = 0
    connections: int = 0
    file_path: str | None = None
    error: str | None = None
    created_at: datetime = dataclass_field(default_factory=utcnow)
    updated_at: datetime = dataclass_field(default_factory=utcnow)
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def short_id(self) -> str:
        return self.id[:8]

    @property
    def percent(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, self.completed_bytes / self.total_bytes * 100.0)

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES

    @property
    def is_active(self) -> bool:
        return self.state in {DownloadState.QUEUED, DownloadState.ACTIVE, DownloadState.PAUSED}

    @classmethod
    def from_row(cls, row: object) -> DownloadRecord:
        return cls(
            id=row["id"],
            user_id=row["user_id"],
            chat_id=row["chat_id"],
            message_id=row["message_id"],
            source_url=row["source_url"],
            kind=row["kind"],
            engine=row["engine"],
            title=row["title"],
            format_key=row["format_key"],
            format_label=row["format_label"],
            state=row["state"],
            engine_gid=row["engine_gid"],
            total_bytes=row["total_bytes"],
            completed_bytes=row["completed_bytes"],
            speed_bps=row["speed_bps"],
            connections=row["connections"],
            file_path=row["file_path"],
            error=row["error"],
            created_at=parse_iso(row["created_at"]) or utcnow(),
            updated_at=parse_iso(row["updated_at"]) or utcnow(),
            started_at=parse_iso(row["started_at"]),
            finished_at=parse_iso(row["finished_at"]),
        )


@dataclass(slots=True)
class LinkRecord:
    """A signed-link nonce tracked for expiry, revocation, and use counting."""

    link_id: str
    download_id: str
    user_id: int
    expires_at: datetime
    max_uses: int = 1
    uses: int = 0
    revoked: bool = False
    created_at: datetime = dataclass_field(default_factory=utcnow)

    @classmethod
    def from_row(cls, row: object) -> LinkRecord:
        return cls(
            link_id=row["link_id"],
            download_id=row["download_id"],
            user_id=row["user_id"],
            expires_at=parse_iso(row["expires_at"]) or utcnow(),
            max_uses=row["max_uses"],
            uses=row["uses"],
            revoked=bool(row["revoked"]),
            created_at=parse_iso(row["created_at"]) or utcnow(),
        )
