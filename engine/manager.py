"""Download coordination: queueing, engine sync, progress, and completion links."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol
from urllib.parse import urljoin
from uuid import uuid4

import httpx

from config import Settings
from db.models import (
    DownloadRecord,
    DownloadState,
    EngineKind,
    LinkRecord,
)
from db.store import Database
from engine.aria2_rpc import Aria2Client, Aria2Error
from engine.detect import (
    HostResolver,
    Source,
    SourceError,
    SourceKind,
    detect_source,
    ensure_public_target,
    filename_from_url,
)
from engine.disk import DiskError, DiskGuard
from engine.progress import JobProgress, ProgressThrottle, render_progress
from engine.ytdlp_runner import (
    DownloadProgress,
    FormatChoice,
    MediaMetadata,
    YtDlpCancelled,
    YtDlpError,
    YtDlpRunner,
    choice_by_key,
    sanitize_filename,
)
from web.temp_links import SignedLinkService

logger = logging.getLogger(__name__)

MAX_TORRENT_BYTES = 8 * 1024 * 1024
MAX_TORRENT_REDIRECTS = 3
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})

_ARIA2_STATE_MAP = {
    "waiting": DownloadState.QUEUED,
    "active": DownloadState.ACTIVE,
    "paused": DownloadState.PAUSED,
    "complete": DownloadState.COMPLETED,
    "error": DownloadState.FAILED,
    "removed": DownloadState.CANCELLED,
}


class DownloadError(RuntimeError):
    """Base class for problems that should be shown to the operator."""


class DownloadRejected(DownloadError):
    """Policy, disk, or validation rejected a download before queueing."""


class DownloadNotFound(DownloadError):
    """No owned download matches the given id."""


class DownloadStateError(DownloadError):
    """The requested transition is not legal for the current job state."""


class ProgressSink(Protocol):
    """The bot-facing surface of one self-updating status message."""

    async def update(self, record: DownloadRecord, text: str) -> None:
        """Replace the progress text and controls for one record."""

    async def finished(self, record: DownloadRecord, link_url: str | None) -> None:
        """Render the terminal state, optionally with a signed link."""



ProgressCallback = Callable[[DownloadProgress], Awaitable[None] | None]


class DownloadManager:
    """Coordinates engines, persistence, disk policy, and progress reporting."""

    def __init__(
        self,
        settings: Settings,
        store: Database,
        aria2: Aria2Client,
        ytdlp: YtDlpRunner,
        disk: DiskGuard,
        links: SignedLinkService,
        *,
        fetcher: Callable[[str], Awaitable[bytes]] | None = None,
        resolver: HostResolver | None = None,
        http_client: httpx.AsyncClient | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.settings = settings
        self.store = store
        self.aria2 = aria2
        self.ytdlp = ytdlp
        self.disk = disk
        self.links = links
        self._fetcher = fetcher or self._fetch_torrent
        self._resolver = resolver
        self._http_client = http_client
        self._sleep = sleep
        self._clock = clock
        self.download_dir = Path(settings.download_dir).resolve()
        self.poll_interval = float(settings.aria2_poll_interval)
        self.edit_interval = float(settings.progress_edit_interval)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._shutdown = False

    # ------------------------------------------------------------------ intake

    def classify(self, url: str) -> Source:
        try:
            return detect_source(
                url, allow_private_targets=self.settings.allow_private_targets
            )
        except SourceError as exc:
            raise DownloadRejected(str(exc)) from exc

    async def _validate_target(self, url: str) -> None:
        try:
            await ensure_public_target(
                url,
                allow_private_targets=self.settings.allow_private_targets,
                resolver=self._resolver,
            )
        except SourceError as exc:
            raise DownloadRejected(str(exc)) from exc

    async def probe(self, url: str) -> MediaMetadata:
        source = self.classify(url)
        if source.kind is not SourceKind.MEDIA:
            raise DownloadRejected("That target is not a media page.")
        await self._validate_target(source.url)
        try:
            metadata = await self.ytdlp.probe(source.url)
        except YtDlpError as exc:
            raise DownloadRejected(str(exc)) from exc
        limit = self.settings.max_duration_seconds
        if limit and metadata.duration and metadata.duration > limit:
            raise DownloadRejected(
                f"This media is {metadata.duration}s long; the configured limit is {limit}s."
            )
        return metadata

    async def enqueue_http(
        self,
        *,
        user_id: int,
        chat_id: int,
        urls: list[str],
        title: str | None = None,
    ) -> DownloadRecord:
        if not urls or len(urls) > 8:
            raise DownloadRejected("Provide between one and eight HTTP file URLs.")
        sources = [self.classify(url) for url in urls]
        if any(source.kind is not SourceKind.HTTP_FILE for source in sources):
            raise DownloadRejected("Every mirror must be a direct HTTP(S) file.")
        for source in sources:
            await self._validate_target(source.url)
        self.download_dir.mkdir(parents=True, exist_ok=True)
        self._preflight(0)
        job_id = new_job_id()
        base_name = sanitize_filename(
            filename_from_url(sources[0].url) or "download.bin", fallback="download.bin"
        )
        out_name = sanitize_filename(f"{job_id}-{base_name}", max_length=200)
        options = {
            "dir": str(self.download_dir),
            "out": out_name,
            "auto-file-renaming": "false",
            "allow-overwrite": "false",
            "max-connection-per-server": "4",
            "split": "4",
            "min-split-size": "1M",
            "seed-time": "0",
        }
        try:
            gid = await self.aria2.add_uri([source.url for source in sources], options)
        except Aria2Error as exc:
            raise DownloadError(f"aria2 rejected the download: {exc.message}") from exc
        record = DownloadRecord(
            id=job_id,
            user_id=user_id,
            chat_id=chat_id,
            source_url=sources[0].url,
            kind=SourceKind.HTTP_FILE.value,
            engine=EngineKind.ARIA2.value,
            title=(title or base_name)[:300],
            engine_gid=gid,
        )
        try:
            return await self.store.downloads.create(record)
        except Exception:
            with contextlib.suppress(Aria2Error):
                await self.aria2.remove(gid)
            raise

    async def enqueue_magnet(
        self,
        *,
        user_id: int,
        chat_id: int,
        url: str,
        title: str | None = None,
    ) -> DownloadRecord:
        source = self.classify(url)
        if source.kind is not SourceKind.MAGNET:
            raise DownloadRejected("That target is not a magnet link.")
        await self._validate_target(source.url)
        self._preflight(0)
        job_id = new_job_id()
        options = {
            "dir": str(self.download_dir),
            "seed-time": "0",
            "bt-save-metadata": "true",
        }
        try:
            gid = await self.aria2.add_uri([source.url], options)
        except Aria2Error as exc:
            raise DownloadError(f"aria2 rejected the magnet: {exc.message}") from exc
        record = DownloadRecord(
            id=job_id,
            user_id=user_id,
            chat_id=chat_id,
            source_url=source.url,
            kind=SourceKind.MAGNET.value,
            engine=EngineKind.ARIA2.value,
            title=(title or "Magnet download")[:300],
            engine_gid=gid,
        )
        try:
            return await self.store.downloads.create(record)
        except Exception:
            with contextlib.suppress(Aria2Error):
                await self.aria2.remove(gid)
            raise

    async def enqueue_torrent(
        self,
        *,
        user_id: int,
        chat_id: int,
        url: str,
        title: str | None = None,
    ) -> DownloadRecord:
        source = self.classify(url)
        if source.kind is not SourceKind.TORRENT:
            raise DownloadRejected("That target is not a .torrent file URL.")
        await self._validate_target(source.url)
        self._preflight(0)
        try:
            payload = await self._fetcher(source.url)
        except (httpx.HTTPError, OSError) as exc:
            raise DownloadError(f"Could not download the torrent file: {type(exc).__name__}") from exc
        if not payload or len(payload) > MAX_TORRENT_BYTES:
            raise DownloadRejected("The torrent file is empty or larger than 8 MiB.")
        if not payload.lstrip().startswith(b"d"):
            raise DownloadRejected("The downloaded file is not a bencoded torrent.")
        job_id = new_job_id()
        base_name = sanitize_filename(
            (source.filename or "torrent").removesuffix(".torrent"), fallback="torrent"
        )
        options = {
            "dir": str(self.download_dir),
            "seed-time": "0",
            "bt-save-metadata": "true",
            "follow-torrent": "true",
        }
        try:
            gid = await self.aria2.add_torrent(payload, options)
        except Aria2Error as exc:
            raise DownloadError(f"aria2 rejected the torrent: {exc.message}") from exc
        record = DownloadRecord(
            id=job_id,
            user_id=user_id,
            chat_id=chat_id,
            source_url=source.url,
            kind=SourceKind.TORRENT.value,
            engine=EngineKind.ARIA2.value,
            title=(title or base_name)[:300],
            engine_gid=gid,
        )
        try:
            return await self.store.downloads.create(record)
        except Exception:
            with contextlib.suppress(Aria2Error):
                await self.aria2.remove(gid)
            raise

    async def enqueue_media(
        self,
        *,
        user_id: int,
        chat_id: int,
        metadata: MediaMetadata,
        choice: FormatChoice,
    ) -> DownloadRecord:
        if not choice.available:
            raise DownloadRejected("That format is not available for this media.")
        try:
            choice_by_key(choice.key)
        except ValueError as exc:
            raise DownloadRejected(str(exc)) from exc
        if choice.filesize and choice.filesize > self.settings.max_download_bytes > 0:
            raise DownloadRejected("The selected format exceeds MAX_DOWNLOAD_GB.")
        await self._validate_target(metadata.url)
        self._preflight(choice.filesize or 0)
        record = DownloadRecord(
            id=new_job_id(),
            user_id=user_id,
            chat_id=chat_id,
            source_url=metadata.url,
            kind=SourceKind.MEDIA.value,
            engine=EngineKind.YTDLP.value,
            title=metadata.title[:300],
            format_key=choice.key,
            format_label=choice.title,
        )
        return await self.store.downloads.create(record)

    def _preflight(self, expected_bytes: int) -> None:
        try:
            decision = self.disk.preflight(expected_bytes)
        except DiskError as exc:
            raise DownloadRejected(str(exc)) from exc
        if not decision.allowed:
            raise DownloadRejected(decision.short_reason)
        self.download_dir.mkdir(parents=True, exist_ok=True)

    # -------------------------------------------------------------- operations

    async def get(self, job_id: str, user_id: int) -> DownloadRecord:
        record = await self.store.downloads.get_for_user(job_id, user_id)
        if record is None:
            raise DownloadNotFound("No download with that id belongs to you.")
        return record

    async def sync(self, job_id: str) -> DownloadRecord:
        record = await self.store.downloads.get(job_id)
        if record is None:
            raise DownloadNotFound("No download with that id exists.")
        if record.engine != EngineKind.ARIA2 or not record.engine_gid:
            return record
        if record.state not in {
            DownloadState.QUEUED,
            DownloadState.ACTIVE,
            DownloadState.PAUSED,
        }:
            return record
        try:
            status = await self.aria2.tell_status(record.engine_gid)
        except Aria2Error as exc:
            if exc.code == 3 or "not found" in exc.message.lower():
                await self.store.downloads.set_state(
                    job_id, DownloadState.FAILED, error="aria2 no longer knows this job"
                )
                return await self.store.downloads.get(job_id) or record
            raise DownloadError(f"aria2 status unavailable: {exc.message}") from exc

        if (
            self.settings.max_download_bytes
            and status.total_length > self.settings.max_download_bytes
        ):
            with contextlib.suppress(Aria2Error):
                await self.aria2.remove(status.gid)
            await self.store.downloads.set_state(
                job_id,
                DownloadState.FAILED,
                error="download exceeds MAX_DOWNLOAD_GB",
            )
            return await self.store.downloads.get(job_id) or record

        await self.store.downloads.set_progress(
            job_id,
            total_bytes=status.total_length,
            completed_bytes=status.completed_length,
            speed_bps=status.download_speed,
            connections=status.connections,
        )
        target_state = _ARIA2_STATE_MAP.get(status.status, DownloadState.ACTIVE)
        error = status.error_message if status.status == "error" else None
        file_path: str | None = None
        if status.status == "complete":
            output = status.output_path
            if output:
                resolved = Path(output).resolve()
                if not resolved.is_relative_to(self.download_dir):
                    await self.store.downloads.set_state(
                        job_id,
                        DownloadState.FAILED,
                        error="aria2 reported a path outside the download directory",
                    )
                    return await self.store.downloads.get(job_id) or record
                file_path = str(resolved)
        await self.store.downloads.set_state(
            job_id,
            target_state,
            error=error,
            file_path=file_path,
            clear_error=target_state is DownloadState.ACTIVE,
        )
        refreshed = await self.store.downloads.get(job_id)
        return refreshed or record

    async def pause(self, job_id: str, user_id: int) -> DownloadRecord:
        record = await self.get(job_id, user_id)
        if record.engine != EngineKind.ARIA2:
            raise DownloadStateError("Media downloads cannot be paused; cancel and retry.")
        if record.state not in {DownloadState.ACTIVE, DownloadState.QUEUED}:
            raise DownloadStateError("Only an active download can be paused.")
        if not record.engine_gid:
            raise DownloadStateError("This job has no engine id yet.")
        try:
            await self.aria2.pause(record.engine_gid)
        except Aria2Error as exc:
            raise DownloadError(f"aria2 could not pause the job: {exc.message}") from exc
        await self.store.downloads.set_state(job_id, DownloadState.PAUSED)
        return await self.store.downloads.get(job_id) or record

    async def resume(self, job_id: str, user_id: int) -> DownloadRecord:
        record = await self.get(job_id, user_id)
        if record.engine != EngineKind.ARIA2:
            raise DownloadStateError("Media downloads cannot be resumed.")
        if record.state != DownloadState.PAUSED:
            raise DownloadStateError("Only a paused download can be resumed.")
        if not record.engine_gid:
            raise DownloadStateError("This job has no engine id yet.")
        try:
            await self.aria2.unpause(record.engine_gid)
        except Aria2Error as exc:
            raise DownloadError(f"aria2 could not resume the job: {exc.message}") from exc
        await self.store.downloads.set_state(
            job_id, DownloadState.ACTIVE, clear_error=True
        )
        return await self.store.downloads.get(job_id) or record

    async def cancel(self, job_id: str, user_id: int) -> DownloadRecord:
        record = await self.get(job_id, user_id)
        if record.is_terminal:
            return record
        if record.engine == EngineKind.ARIA2 and record.engine_gid:
            try:
                await self.aria2.remove(record.engine_gid)
            except Aria2Error as exc:
                if exc.code != 3 and "not found" not in exc.message.lower():
                    raise DownloadError(f"aria2 could not remove the job: {exc.message}") from exc
        event = self._cancel_events.get(job_id)
        if event is not None:
            event.set()
        task = self._tasks.get(job_id)
        current = asyncio.current_task()
        if task is not None and task is not current and not task.done():
            task.cancel()
        await self.store.downloads.set_state(job_id, DownloadState.CANCELLED, clear_error=True)
        return await self.store.downloads.get(job_id) or record

    # --------------------------------------------------------------- reporting

    def render_text(self, record: DownloadRecord) -> str:
        free: int | None
        try:
            free = self.disk.snapshot().free
        except DiskError:
            free = None
        eta = None
        if record.speed_bps and record.total_bytes > record.completed_bytes:
            eta = int((record.total_bytes - record.completed_bytes) / record.speed_bps)
        return render_progress(
            JobProgress(
                title=record.title,
                engine="yt-dlp" if record.engine == EngineKind.YTDLP else "aria2",
                state=str(record.state),
                total_bytes=record.total_bytes,
                completed_bytes=record.completed_bytes,
                speed_bps=record.speed_bps,
                eta_seconds=eta,
                connections=record.connections,
                free_bytes=free,
                error=record.error,
            )
        )

    def start_monitor(self, job_id: str, sink: ProgressSink) -> asyncio.Task[None]:
        existing = self._tasks.get(job_id)
        if existing is not None and not existing.done():
            return existing
        if self._shutdown:
            raise DownloadStateError("The download manager is shutting down.")
        task = asyncio.create_task(
            self._monitor(job_id, sink, ProgressThrottle(self.edit_interval, self._clock)),
            name=f"monitor-{job_id}",
        )
        self._tasks[job_id] = task

        def _done(finished: asyncio.Task[None]) -> None:
            self._tasks.pop(job_id, None)
            if not finished.cancelled() and finished.exception() is not None:
                logger.error(
                    "download monitor crashed id=%s error=%s",
                    job_id,
                    finished.exception(),
                )

        task.add_done_callback(_done)
        return task

    async def _monitor(
        self, job_id: str, sink: ProgressSink, throttle: ProgressThrottle
    ) -> None:
        record = await self.store.downloads.get(job_id)
        if record is None:
            return
        try:
            if record.engine == EngineKind.YTDLP:
                final = await self._run_media(record, sink, throttle)
            else:
                final = await self._poll_engine(record, sink, throttle)
            link = await self._issue_link(final) if final.state == DownloadState.COMPLETED else None
            await self._safe_finished(sink, final, link)
        except asyncio.CancelledError:
            # Explicit cancellation updates the row before cancelling the task;
            # shutdown calls mark_interrupted() after all monitors stop.
            raise
        except Exception as exc:
            logger.exception("download failed id=%s", job_id)
            message = str(exc)[:300] or type(exc).__name__
            await self.store.downloads.set_state(job_id, DownloadState.FAILED, error=message)
            refreshed = await self.store.downloads.get(job_id)
            if refreshed is not None:
                await self._safe_finished(sink, refreshed, None)

    async def _poll_engine(
        self, record: DownloadRecord, sink: ProgressSink, throttle: ProgressThrottle
    ) -> DownloadRecord:
        while True:
            current = await self.sync(record.id)
            if throttle.ready(force=current.is_terminal):
                await self._safe_update(sink, current)
            if current.is_terminal:
                return current
            await self._sleep(self.poll_interval)

    async def _run_media(
        self, record: DownloadRecord, sink: ProgressSink, throttle: ProgressThrottle
    ) -> DownloadRecord:
        await self.store.downloads.set_state(record.id, DownloadState.ACTIVE, clear_error=True)
        choice = choice_by_key(record.format_key or "720p")
        cancel_event = asyncio.Event()
        self._cancel_events[record.id] = cancel_event

        async def on_progress(progress: DownloadProgress) -> None:
            await self.store.downloads.set_progress(
                record.id,
                total_bytes=progress.total_bytes,
                completed_bytes=progress.downloaded_bytes,
                speed_bps=progress.speed_bps or 0,
            )
            if throttle.ready():
                current = await self.store.downloads.get(record.id)
                if current is not None:
                    await self._safe_update(sink, current)

        try:
            path = await self.ytdlp.download(
                record.source_url,
                choice,
                record.id,
                self.download_dir,
                on_progress=on_progress,
                cancel_event=cancel_event,
            )
        except YtDlpCancelled:
            await self.store.downloads.set_state(
                record.id, DownloadState.CANCELLED, clear_error=True
            )
            return await self.store.downloads.get(record.id) or record
        except YtDlpError as exc:
            raise DownloadError(str(exc)) from exc
        finally:
            self._cancel_events.pop(record.id, None)

        resolved = Path(path).resolve()
        if not resolved.is_relative_to(self.download_dir):
            raise DownloadError("yt-dlp produced a file outside the download directory")
        size = resolved.stat().st_size
        await self.store.downloads.set_progress(
            record.id, total_bytes=size, completed_bytes=size, speed_bps=0
        )
        await self.store.downloads.set_state(
            record.id, DownloadState.COMPLETED, file_path=str(resolved)
        )
        return await self.store.downloads.get(record.id) or record

    async def _issue_link(self, record: DownloadRecord) -> str | None:
        if not record.file_path:
            return None
        path = Path(record.file_path)
        if not path.is_file():
            return None
        signed = self.links.create(
            download_id=record.id,
            user_id=record.user_id,
            filename=sanitize_filename(path.name),
        )
        expires = datetime.fromtimestamp(signed.payload.expires_at, tz=UTC)
        try:
            await self.store.links.issue(
                LinkRecord(
                    link_id=signed.payload.jti,
                    download_id=record.id,
                    user_id=record.user_id,
                    expires_at=expires,
                    max_uses=signed.payload.max_uses,
                )
            )
        except Exception:
            logger.exception("could not persist signed link id=%s", record.id)
            return None
        return signed.url

    async def _safe_update(self, sink: ProgressSink, record: DownloadRecord) -> None:
        try:
            await sink.update(record, self.render_text(record))
        except Exception:
            logger.warning("progress update failed id=%s", record.id, exc_info=True)

    async def _safe_finished(
        self, sink: ProgressSink, record: DownloadRecord, link: str | None
    ) -> None:
        try:
            await sink.finished(record, link)
        except Exception:
            logger.warning("final notification failed id=%s", record.id, exc_info=True)

    async def _fetch_torrent(self, url: str) -> bytes:
        """Fetch a .torrent with manual, revalidated redirects and a hard size cap."""

        client = self._http_client
        owns_client = client is None
        if client is None:
            client = httpx.AsyncClient(timeout=20.0, follow_redirects=False)
        current = url
        try:
            for _hop in range(MAX_TORRENT_REDIRECTS + 1):
                await self._validate_target(current)
                async with client.stream("GET", current, follow_redirects=False) as response:
                    if response.status_code in _REDIRECT_STATUSES:
                        location = response.headers.get("location")
                        if not location:
                            raise DownloadRejected("The torrent URL redirected without a target.")
                        current = urljoin(current, location)
                        continue
                    response.raise_for_status()
                    content_length = response.headers.get("content-length")
                    if content_length:
                        try:
                            declared = int(content_length)
                        except ValueError:
                            declared = 0
                        if declared > MAX_TORRENT_BYTES:
                            raise DownloadRejected("The torrent file is larger than 8 MiB.")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > MAX_TORRENT_BYTES:
                            raise DownloadRejected("The torrent file is larger than 8 MiB.")
                        chunks.append(chunk)
                    return b"".join(chunks)
            raise DownloadRejected("The torrent URL redirected too many times.")
        finally:
            if owns_client:
                await client.aclose()

    async def shutdown(self) -> None:
        """Stop local monitors and persist a recoverable state for every job."""

        self._shutdown = True
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        self._cancel_events.clear()
        await self.store.downloads.mark_interrupted()


def new_job_id() -> str:
    return uuid4().hex[:12]
