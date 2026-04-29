"""FastAPI signed downloads, ranges, admin cleanup, and dashboard."""

from __future__ import annotations

import asyncio
import itertools
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from config import Settings
from db.models import DownloadRecord, LinkRecord, utcnow
from db.store import Database
from engine.disk import DiskGuard
from web.app import create_app
from web.temp_links import SignedLinkService

_JOB_COUNTER = itertools.count(1)


def prepare(
    settings: Settings,
    *,
    filename: str = "movie.bin",
    content: bytes = b"0123456789",
    state: str = "completed",
    finished_days_ago: int = 0,
    max_uses: int = 1,
    ttl_seconds: int | None = None,
    now_offset: int = 0,
    outside_root: bool = False,
    revoked: bool = False,
    missing_file: bool = False,
    job_id: str | None = None,
) -> tuple[str, str, str]:
    """Create a job and signed link in a short-lived event loop."""

    token_holder: dict[str, str] = {}
    identifier = job_id or f"webjob{next(_JOB_COUNTER):06d}"

    async def setup() -> None:
        database = Database(settings.database_path)
        await database.connect()
        await database.initialize()
        root = Path(settings.download_dir)
        path = Path(settings.download_dir).parent / "outside.bin" if outside_root else root / filename
        if not missing_file:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
        finished = utcnow() - timedelta(days=finished_days_ago)
        await database.downloads.create(
            DownloadRecord(
                id=identifier,
                user_id=1001,
                chat_id=1001,
                source_url="https://example.com/file.bin",
                kind="http_file",
                engine="aria2",
                title="Movie",
                state=state,
                total_bytes=len(content),
                completed_bytes=len(content),
                file_path=str(path),
                finished_at=finished if state == "completed" else None,
            )
        )
        links = SignedLinkService(
            settings.link_secret, settings.web_base_url, ttl_hours=6, max_uses=max_uses
        )
        issued = links.create(
            download_id=identifier,
            user_id=1001,
            filename=filename,
            now=time.time() + now_offset,
            ttl_seconds=ttl_seconds,
        )
        await database.links.issue(
            LinkRecord(
                link_id=issued.payload.jti,
                download_id=identifier,
                user_id=1001,
                expires_at=datetime.fromtimestamp(issued.payload.expires_at, tz=UTC),
                max_uses=issued.payload.max_uses,
            )
        )
        if revoked:
            await database.links.revoke(issued.payload.jti)
        token_holder["token"] = issued.token
        token_holder["jti"] = issued.payload.jti
        token_holder["path"] = str(path)
        await database.close()

    asyncio.run(setup())
    return token_holder["token"], token_holder["jti"], token_holder["path"]


def make_app(settings: Settings, *, min_free_bytes: int = 0, free: int = 70 * 1024**3):
    store = Database(settings.database_path)
    links = SignedLinkService(settings.link_secret, settings.web_base_url, ttl_hours=6)
    disk = DiskGuard(
        settings.download_dir,
        min_free_bytes=min_free_bytes,
        usage_fn=lambda path: SimpleNamespace(
            total=100 * 1024**3, used=100 * 1024**3 - free, free=free
        ),
    )
    return create_app(settings, store, links, disk), store


def test_healthz_and_security_headers(settings: Settings) -> None:
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            response = client.get("/healthz")
            assert response.status_code == 200
            assert response.json() == {"status": "ok"}
            assert response.headers["x-content-type-options"] == "nosniff"
            assert response.headers["x-frame-options"] == "DENY"
            assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
    finally:
        asyncio.run(store.close())


def test_valid_download_is_one_time(settings: Settings) -> None:
    token, _jti, _path = prepare(settings)
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            first = client.get(f"/d/{token}")
            assert first.status_code == 200
            assert first.content == b"0123456789"
            assert "attachment" in first.headers["content-disposition"]
            assert first.headers["accept-ranges"] == "bytes"
            assert first.headers["cache-control"] == "private, no-store"
            second = client.get(f"/d/{token}")
            assert second.status_code == 410
    finally:
        asyncio.run(store.close())


def test_range_request_returns_partial_content(settings: Settings) -> None:
    token, _jti, _path = prepare(settings, content=b"0123456789", max_uses=2)
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            response = client.get(f"/d/{token}", headers={"Range": "bytes=2-5"})
            assert response.status_code == 206
            assert response.content == b"2345"
            assert response.headers["content-range"] == "bytes 2-5/10"
            assert response.headers["content-length"] == "4"
            invalid = client.get(f"/d/{token}", headers={"Range": "bytes=99-100"})
            assert invalid.status_code == 416
            assert invalid.headers["content-range"] == "bytes */10"
    finally:
        asyncio.run(store.close())


def test_expired_tampered_and_revoked_links(settings: Settings) -> None:
    expired_token, _, _ = prepare(settings, now_offset=-7200, ttl_seconds=60)
    tampered_token, _, _ = prepare(settings, filename="other.bin")
    revoked_token, _, _ = prepare(settings, filename="revoked.bin", revoked=True)
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            assert client.get(f"/d/{expired_token}").status_code == 410
            body, signature = tampered_token.split(".")
            tampered = body[:-1] + ("A" if body[-1] != "A" else "B") + "." + signature
            assert client.get(f"/d/{tampered}").status_code == 404
            assert client.get(f"/d/{revoked_token}").status_code == 403
    finally:
        asyncio.run(store.close())


def test_path_outside_root_is_blocked(settings: Settings) -> None:
    token, _jti, path = prepare(settings, outside_root=True)
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            response = client.get(f"/d/{token}")
            assert response.status_code == 403
            assert path not in response.text
    finally:
        asyncio.run(store.close())


def test_missing_file_returns_404(settings: Settings) -> None:
    token, _jti, _path = prepare(settings, missing_file=True)
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            assert client.get(f"/d/{token}").status_code == 404
    finally:
        asyncio.run(store.close())


def test_cleanup_requires_admin_token(settings: Settings) -> None:
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            assert client.post("/api/cleanup", json={"dry_run": True}).status_code == 401
            assert (
                client.post(
                    "/api/cleanup",
                    json={"dry_run": True},
                    headers={"Authorization": "Bearer wrong"},
                ).status_code
                == 401
            )
    finally:
        asyncio.run(store.close())


def test_cleanup_dry_run_and_real_removal(settings: Settings) -> None:
    token, _jti, path = prepare(settings, filename="old.bin", finished_days_ago=5)
    app, store = make_app(settings, min_free_bytes=10 * 1024**3, free=0)
    headers = {"Authorization": f"Bearer {settings.admin_api_token}"}
    try:
        with TestClient(app) as client:
            dry = client.post("/api/cleanup", json={"dry_run": True}, headers=headers)
            assert dry.status_code == 200
            assert dry.json()["removed"] == 1
            assert Path(path).exists()
            assert client.get(f"/d/{token}").status_code == 200
    finally:
        asyncio.run(store.close())

    token, _jti, path = prepare(settings, filename="old2.bin", finished_days_ago=5)
    app, store = make_app(settings, min_free_bytes=10 * 1024**3, free=0)
    try:
        with TestClient(app) as client:
            real = client.post("/api/cleanup", json={}, headers=headers)
            assert real.status_code == 200
            assert real.json()["removed"] >= 1
            assert real.json()["bytes_freed"] >= 1
            assert not Path(path).exists()
    finally:
        asyncio.run(store.close())


def test_stats_and_dashboard(settings: Settings) -> None:
    prepare(settings)
    app, store = make_app(settings)
    try:
        with TestClient(app) as client:
            stats = client.get("/api/stats")
            assert stats.status_code == 200
            assert stats.json()["downloads"]["completed"] == 1
            dashboard = client.get("/")
            assert dashboard.status_code == 200
            assert "Download console" in dashboard.text
            assert "completed" in dashboard.text
    finally:
        asyncio.run(store.close())
