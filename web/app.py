"""FastAPI companion: health checks, signed downloads, stats, and admin cleanup."""

from __future__ import annotations

import hmac
import html
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from config import Settings
from db.store import Database
from engine.disk import DiskError, DiskGuard, DiskUsage
from engine.progress import format_bytes
from scheduler.jobs import cleanup_completed_files
from web.temp_links import LinkError, LinkPayload, SignedLinkService

CHUNK_SIZE = 64 * 1024


class CleanupRequest(BaseModel):
    dry_run: bool = False


class CleanupResponse(BaseModel):
    removed: int
    bytes_freed: int
    skipped: int
    dry_run: bool
    removed_paths: list[str] = Field(default_factory=list)


class StatsResponse(BaseModel):
    downloads: dict[str, int]
    active: int
    disk_free_bytes: int
    disk_total_bytes: int
    disk_free_percent: float


class RangeNotSatisfiable(Exception):
    def __init__(self, size: int) -> None:
        self.size = size
        super().__init__("requested range is not satisfiable")


def parse_byte_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse a single-range HTTP header into inclusive start/end offsets."""

    if not header:
        return None
    if size <= 0 or not header.lower().startswith("bytes="):
        raise RangeNotSatisfiable(size)
    specification = header[6:].strip()
    if not specification or "," in specification or "-" not in specification:
        raise RangeNotSatisfiable(size)
    start_text, _, end_text = specification.partition("-")
    try:
        if start_text == "":
            suffix = int(end_text)
            if suffix <= 0:
                raise RangeNotSatisfiable(size)
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_text)
            end = int(end_text) if end_text else size - 1
    except ValueError as exc:
        raise RangeNotSatisfiable(size) from exc
    if start < 0 or start >= size or end < start:
        raise RangeNotSatisfiable(size)
    return start, min(end, size - 1)


def iter_file(path: Path, start: int = 0, length: int | None = None) -> Iterator[bytes]:
    with path.open("rb") as handle:
        handle.seek(start)
        remaining = length
        while remaining is None or remaining > 0:
            chunk = handle.read(CHUNK_SIZE if remaining is None else min(CHUNK_SIZE, remaining))
            if not chunk:
                break
            yield chunk
            if remaining is not None:
                remaining -= len(chunk)


def content_disposition(filename: str) -> str:
    safe_ascii = filename.encode("ascii", "ignore").decode("ascii").replace('"', "_")
    safe_ascii = safe_ascii or "download.bin"
    return f"attachment; filename=\"{safe_ascii}\"; filename*=UTF-8''{quote(filename)}"


def _download_headers(filename: str, size: int) -> dict[str, str]:
    return {
        "Content-Disposition": content_disposition(filename),
        "Accept-Ranges": "bytes",
        "Content-Length": str(size),
        "Content-Type": "application/octet-stream",
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    }


async def _stats(store: Database, disk: DiskGuard) -> StatsResponse:
    counts = await store.downloads.stats()
    active = counts.get("queued", 0) + counts.get("active", 0) + counts.get("paused", 0)
    try:
        usage = disk.snapshot()
    except DiskError:
        usage = DiskUsage(total=0, used=0, free=0)
    return StatsResponse(
        downloads=counts,
        active=active,
        disk_free_bytes=usage.free,
        disk_total_bytes=usage.total,
        disk_free_percent=round(usage.free_percent, 1),
    )


def _dashboard_page(stats: StatsResponse) -> str:
    rows = "".join(
        f"<tr><td>{html.escape(state)}</td><td>{count}</td></tr>"
        for state, count in stats.downloads.items()
    )
    free = html.escape(format_bytes(stats.disk_free_bytes))
    total = html.escape(format_bytes(stats.disk_total_bytes))
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="30">
  <title>Download console</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{ font-family: system-ui, sans-serif; margin: 0; background: #101418; color: #e7edf3; }}
    main {{ max-width: 720px; margin: 0 auto; padding: 40px 20px; }}
    h1 {{ font-size: 1.5rem; margin-bottom: 4px; }}
    p.muted {{ color: #93a4b5; margin-top: 0; }}
    section {{ background: #182028; border: 1px solid #263340; border-radius: 10px; padding: 20px; margin-top: 20px; }}
    table {{ width: 100%; border-collapse: collapse; }}
    td {{ padding: 6px 0; border-bottom: 1px solid #263340; }}
    td:last-child {{ text-align: right; font-variant-numeric: tabular-nums; }}
    .bar {{ height: 10px; background: #263340; border-radius: 5px; overflow: hidden; margin: 10px 0; }}
    .bar span {{ display: block; height: 100%; background: #3d9be9; width: {stats.disk_free_percent}%; }}
    footer {{ color: #6f8194; margin-top: 24px; font-size: .85rem; }}
  </style>
</head>
<body>
<main>
  <h1>Download console</h1>
  <p class="muted">Live server state, refreshed every 30 seconds.</p>
  <section>
    <h2>Disk</h2>
    <div class="bar" role="img" aria-label="{stats.disk_free_percent}% free"><span></span></div>
    <p>{free} free of {total} ({stats.disk_free_percent}%)</p>
  </section>
  <section>
    <h2>Jobs</h2>
    <table>{rows}<tr><td>active total</td><td>{stats.active}</td></tr></table>
  </section>
  <footer>Signed download links expire automatically. This dashboard exposes aggregate data only.</footer>
</main>
</body>
</html>"""


def create_app(
    settings: Settings,
    store: Database,
    links: SignedLinkService,
    disk: DiskGuard,
) -> FastAPI:
    """Build the FastAPI application with injected services."""

    app = FastAPI(
        title="Download console",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.settings = settings
    app.state.store = store
    app.state.links = links
    app.state.disk = disk

    @app.middleware("http")
    async def security_headers(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault(
            "Content-Security-Policy",
            "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; base-uri 'none'",
        )
        return response

    @app.get("/healthz")
    async def healthz() -> JSONResponse:
        try:
            await app.state.store.fetch_one("SELECT 1")
        except Exception:
            return JSONResponse({"status": "unavailable"}, status_code=503)
        return JSONResponse({"status": "ok"})

    @app.get("/", response_class=HTMLResponse)
    async def dashboard() -> HTMLResponse:
        stats = await _stats(app.state.store, app.state.disk)
        return HTMLResponse(_dashboard_page(stats))

    @app.get("/api/stats", response_model=StatsResponse)
    async def stats() -> StatsResponse:
        return await _stats(app.state.store, app.state.disk)

    @app.post("/api/cleanup", response_model=CleanupResponse)
    async def cleanup(request: Request, payload: CleanupRequest | None = None) -> CleanupResponse:
        expected_token = settings.admin_api_token
        if not expected_token:
            raise HTTPException(status_code=503, detail="Admin API is not configured.")
        authorization = request.headers.get("authorization", "")
        if not hmac.compare_digest(authorization, f"Bearer {expected_token}"):
            raise HTTPException(
                status_code=401,
                detail="Unauthorized.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        request_payload = payload or CleanupRequest()
        try:
            result = await cleanup_completed_files(
                app.state.store,
                app.state.disk,
                ttl_hours=settings.cleanup_ttl_hours,
                dry_run=request_payload.dry_run,
            )
        except DiskError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        return CleanupResponse(
            removed=len(result.removed),
            bytes_freed=result.bytes_freed,
            skipped=len(result.skipped),
            dry_run=result.dry_run,
            removed_paths=[path.name for path in result.removed],
        )

    @app.get("/d/{token}")
    async def download(token: str, request: Request) -> Response:
        try:
            payload: LinkPayload = app.state.links.verify(token)
        except LinkError as exc:
            return JSONResponse({"error": exc.message}, status_code=exc.status_code)

        outcome = await app.state.store.links.consume(payload.jti)
        if not outcome.allowed:
            status = 403 if outcome.status.value == "revoked" else 410
            if outcome.status.value == "not_found":
                status = 403
            return JSONResponse(
                {"error": "This download link is no longer valid."}, status_code=status
            )

        record = await app.state.store.downloads.get(payload.download_id)
        if record is None:
            return JSONResponse({"error": "This download is not available."}, status_code=404)
        if record.user_id != payload.user_id:
            return JSONResponse({"error": "This link is not valid for this download."}, status_code=403)
        if not record.file_path:
            return JSONResponse({"error": "The file is no longer available."}, status_code=404)

        root = Path(settings.download_dir).resolve()
        try:
            candidate = Path(record.file_path).resolve(strict=True)
        except OSError:
            return JSONResponse({"error": "The file is no longer available."}, status_code=404)
        if not candidate.is_relative_to(root):
            return JSONResponse({"error": "The file is outside the download directory."}, status_code=403)
        if not candidate.is_file():
            return JSONResponse({"error": "The file is no longer available."}, status_code=404)

        size = candidate.stat().st_size
        range_header = request.headers.get("range")
        try:
            requested = parse_byte_range(range_header, size)
        except RangeNotSatisfiable:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
            )
        filename = payload.filename
        headers = _download_headers(filename, size)
        if requested is None:
            return StreamingResponse(iter_file(candidate), media_type="application/octet-stream", headers=headers)
        start, end = requested
        length = end - start + 1
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(length)
        return StreamingResponse(
            iter_file(candidate, start, length),
            status_code=206,
            media_type="application/octet-stream",
            headers=headers,
        )

    return app
