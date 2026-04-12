"""SQLite persistence with WAL, foreign keys, transactions, and schema versioning."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import aiosqlite

from db.models import StoreError, utcnow

SCHEMA_VERSION = 1
_SCHEMA_PATH = Path(__file__).with_name("schema.sql")


class SchemaError(StoreError):
    """Raised when the on-disk schema is newer than this application supports."""


class Database:
    """Owns the aiosqlite connection and exposes repositories."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._connection: aiosqlite.Connection | None = None
        self._connect_lock = asyncio.Lock()
        self._transaction_lock = asyncio.Lock()
        from db.repositories import DownloadRepository, LinkRepository

        self.downloads = DownloadRepository(self)
        self.links = LinkRepository(self)

    @property
    def connected(self) -> bool:
        return self._connection is not None

    async def connection(self) -> aiosqlite.Connection:
        if self._connection is not None:
            return self._connection
        async with self._connect_lock:
            if self._connection is None:
                await self._open()
        assert self._connection is not None
        return self._connection

    async def _open(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = await aiosqlite.connect(str(self.path))
        connection.row_factory = aiosqlite.Row
        await connection.execute("PRAGMA journal_mode=WAL")
        await connection.execute("PRAGMA foreign_keys=ON")
        await connection.execute("PRAGMA busy_timeout=5000")
        await connection.execute("PRAGMA synchronous=NORMAL")
        await connection.commit()
        self._connection = connection

    async def connect(self) -> Database:
        await self.connection()
        return self

    async def initialize(self) -> None:
        """Apply the idempotent schema and record the schema version."""

        connection = await self.connection()
        try:
            await connection.executescript(_SCHEMA_PATH.read_text(encoding="utf-8"))
            cursor = await connection.execute("PRAGMA user_version")
            row = await cursor.fetchone()
            await cursor.close()
            current = int(row[0]) if row else 0
            if current > SCHEMA_VERSION:
                raise SchemaError(
                    f"database schema version {current} is newer than supported {SCHEMA_VERSION}"
                )
            await connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise

    async def schema_version(self) -> int:
        connection = await self.connection()
        cursor = await connection.execute("PRAGMA user_version")
        row = await cursor.fetchone()
        await cursor.close()
        return int(row[0]) if row else 0

    async def close(self) -> None:
        if self._connection is not None:
            await self._connection.close()
            self._connection = None

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[aiosqlite.Connection]:
        """Run a write transaction with rollback on any exception."""

        connection = await self.connection()
        async with self._transaction_lock:
            await connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
            except Exception:
                await connection.rollback()
                raise
            else:
                await connection.commit()

    async def fetch_one(self, sql: str, params: tuple[Any, ...] = ()) -> aiosqlite.Row | None:
        connection = await self.connection()
        cursor = await connection.execute(sql, params)
        row = await cursor.fetchone()
        await cursor.close()
        return row

    async def fetch_all(self, sql: str, params: tuple[Any, ...] = ()) -> list[aiosqlite.Row]:
        connection = await self.connection()
        cursor = await connection.execute(sql, params)
        rows = await cursor.fetchall()
        await cursor.close()
        return list(rows)

    async def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        connection = await self.connection()
        cursor = await connection.execute(sql, params)
        await connection.commit()
        rowcount = cursor.rowcount
        await cursor.close()
        return int(rowcount)

    async def count(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        row = await self.fetch_one(sql, params)
        return int(row[0]) if row else 0


async def open_database(path: Path | str) -> Database:
    """Open and initialize a database in one call."""

    database = Database(path)
    await database.connect()
    await database.initialize()
    return database


def now_iso() -> str:
    from db.models import to_iso

    return to_iso(utcnow()) or ""
