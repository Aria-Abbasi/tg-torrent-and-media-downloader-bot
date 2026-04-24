"""Sandboxed yt-dlp adapter with metadata probing and progress parsing."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import logging
import os
import re
import signal
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from engine.progress import compute_eta

logger = logging.getLogger(__name__)

PROGRESS_PREFIX = "PROGRESS|"
FILE_PREFIX = "FILE:"
PROGRESS_TEMPLATE = (
    "download:PROGRESS|%(progress.downloaded_bytes)s|%(progress.total_bytes)s|"
    "%(progress.speed)s|%(progress.eta)s"
)
_SAFE_KEYS = ("1080p", "720p", "audio")
_VIDEO_SELECTORS = {
    "1080p": (
        "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/"
        "best[height<=1080][ext=mp4]/best[height<=1080]"
    ),
    "720p": (
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/"
        "best[height<=720][ext=mp4]/best[height<=720]"
    ),
    "audio": "bestaudio/best",
}


class YtDlpError(RuntimeError):
    """yt-dlp could not probe or download a target."""


class YtDlpCancelled(YtDlpError):
    """The download was cancelled by the operator."""


class MediaFormat(BaseModel):
    format_id: str = ""
    ext: str = ""
    height: int | None = None
    vcodec: str | None = None
    acodec: str | None = None
    filesize: int | None = None
    tbr: float | None = None


class MediaMetadata(BaseModel):
    url: str
    title: str
    duration: int | None = None
    thumbnail: str | None = None
    is_live: bool = False
    formats: list[MediaFormat] = Field(default_factory=list)

    @property
    def heights(self) -> list[int]:
        values = {item.height for item in self.formats if item.height and item.height > 0}
        return sorted(values, reverse=True)

    def estimate_size(self, height: int | None) -> int | None:
        for item in self.formats:
            if height is not None and item.height == height and item.filesize:
                return int(item.filesize)
            if height is None and item.vcodec in (None, "none") and item.filesize:
                return int(item.filesize)
        for item in self.formats:
            if height is not None and item.height == height and item.tbr and self.duration:
                return int(item.tbr * 1000 / 8 * self.duration)
            if height is None and item.vcodec in (None, "none") and item.tbr and self.duration:
                return int(item.tbr * 1000 / 8 * self.duration)
        if height is None and self.duration:
            return int(self.duration * 128_000 / 8)
        return None


class FormatChoice(BaseModel):
    key: str
    label: str
    ext: str
    available: bool
    filesize: int | None = None

    @property
    def title(self) -> str:
        return "Audio MP3" if self.key == "audio" else self.label


class DownloadProgress(BaseModel):
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    speed_bps: int | None = None
    eta_seconds: int | None = None

    @property
    def percent(self) -> float:
        if not self.total_bytes:
            return 0.0
        return min(100.0, self.downloaded_bytes / self.total_bytes * 100.0)


def sanitize_filename(name: str, fallback: str = "download", max_length: int = 180) -> str:
    """Make an arbitrary title safe for a single directory entry."""

    text = unicodedata.normalize("NFKC", str(name or "")).strip()
    text = re.sub(r"[\\/\x00-\x1f\x7f]", "_", text)
    text = text.replace("..", "_")
    text = re.sub(r"\s+", " ", text).strip(" .")
    if not text or set(text) <= {"_"}:
        text = fallback
    if len(text) > max_length:
        suffix = Path(text).suffix
        if suffix and len(suffix) < 16:
            stem_limit = max(1, max_length - len(suffix))
            text = text[:stem_limit].rstrip(" .") + suffix
        else:
            text = text[:max_length].rstrip(" .")
    return text or fallback


def parse_metadata(payload: dict[str, Any], url: str) -> MediaMetadata:
    if not isinstance(payload, dict):
        raise YtDlpError("yt-dlp metadata is not a JSON object")
    title = str(payload.get("title") or "Untitled media").strip() or "Untitled media"
    duration_value = payload.get("duration")
    duration: int | None
    try:
        duration = int(float(duration_value)) if duration_value is not None else None
    except (TypeError, ValueError):
        duration = None
    if duration is not None and duration <= 0:
        duration = None

    formats: list[MediaFormat] = []
    for item in payload.get("formats") or []:
        if not isinstance(item, dict):
            continue
        height = item.get("height")
        try:
            height_value = int(height) if height is not None else None
        except (TypeError, ValueError):
            height_value = None
        try:
            size_value = int(item["filesize"]) if item.get("filesize") else None
        except (TypeError, ValueError):
            size_value = None
        try:
            tbr_value = float(item["tbr"]) if item.get("tbr") else None
        except (TypeError, ValueError):
            tbr_value = None
        formats.append(
            MediaFormat(
                format_id=str(item.get("format_id") or ""),
                ext=str(item.get("ext") or ""),
                height=height_value,
                vcodec=str(item["vcodec"]) if item.get("vcodec") else None,
                acodec=str(item["acodec"]) if item.get("acodec") else None,
                filesize=size_value,
                tbr=tbr_value,
            )
        )

    thumbnail = payload.get("thumbnail")
    return MediaMetadata(
        url=url,
        title=title,
        duration=duration,
        thumbnail=str(thumbnail) if isinstance(thumbnail, str) else None,
        is_live=bool(payload.get("is_live") or payload.get("live_status") == "is_live"),
        formats=formats,
    )


def format_choices(metadata: MediaMetadata) -> list[FormatChoice]:
    """Return 1080p, 720p, and audio choices with availability resolved."""

    heights = metadata.heights
    choices = []
    for key, height, label in (("1080p", 1080, "1080p MP4"), ("720p", 720, "720p MP4")):
        available = any(value >= height for value in heights)
        choices.append(
            FormatChoice(
                key=key,
                label=label,
                ext="mp4",
                available=available,
                filesize=metadata.estimate_size(height) if available else None,
            )
        )
    choices.append(
        FormatChoice(
            key="audio",
            label="Audio MP3",
            ext="mp3",
            available=True,
            filesize=metadata.estimate_size(None),
        )
    )
    return choices


def choice_by_key(key: str) -> FormatChoice:
    if key not in _SAFE_KEYS:
        raise ValueError(f"unknown format key: {key}")
    if key == "audio":
        return FormatChoice(key=key, label="Audio MP3", ext="mp3", available=True)
    return FormatChoice(key=key, label=f"{key} MP4", ext="mp4", available=True)


def selector_for(key: str) -> str:
    return _VIDEO_SELECTORS.get(key, _VIDEO_SELECTORS["720p"])


def build_download_args(
    binary: str,
    url: str,
    choice: FormatChoice,
    job_id: str,
    out_dir: Path,
    *,
    max_bytes: int = 0,
    max_duration: int = 0,
) -> list[str]:
    """Build a shell-free argv list for one media download."""

    if choice.key not in _SAFE_KEYS:
        raise ValueError(f"unsupported format key: {choice.key}")
    args = [
        binary,
        "--no-playlist",
        "--newline",
        "--no-warnings",
        "--no-mtime",
        "--progress",
        "--progress-template",
        PROGRESS_TEMPLATE,
        "--print",
        "after_move:" + FILE_PREFIX + "%(filepath)s",
        "--format",
        selector_for(choice.key),
        "--output",
        str(Path(out_dir) / f"{job_id}.%(ext)s"),
        "--",
        url,
    ]
    if choice.key == "audio":
        args[1:1] = ["--extract-audio", "--audio-format", "mp3", "--audio-quality", "0"]
    else:
        args[1:1] = ["--merge-output-format", "mp4"]
    if max_bytes > 0:
        args[1:1] = ["--max-filesize", str(int(max_bytes))]
    if max_duration > 0:
        args[1:1] = ["--match-filter", f"duration <= {int(max_duration)}"]
    return args


def parse_progress_line(line: str) -> DownloadProgress | None:
    """Parse one custom yt-dlp progress line, ignoring unrelated output."""

    if not line.startswith(PROGRESS_PREFIX):
        return None
    parts = line.strip().split("|")
    if len(parts) < 5:
        return None

    def number(value: str, *, integer: bool = True) -> float | int | None:
        text = value.strip()
        if text in {"", "NA", "None", "none"}:
            return None
        try:
            return int(float(text)) if integer else float(text)
        except ValueError:
            return None

    downloaded = number(parts[1]) or 0
    total = number(parts[2])
    speed = number(parts[3])
    eta = number(parts[4])
    if total is not None and int(total) <= 0:
        total = None
    return DownloadProgress(
        downloaded_bytes=max(0, int(downloaded)),
        total_bytes=int(total) if total is not None else None,
        speed_bps=max(0, int(speed)) if speed is not None else None,
        eta_seconds=int(eta) if eta is not None and int(eta) >= 0 else None,
    )


@dataclass(slots=True)
class ParsedFile:
    path: Path


class YtDlpRunner:
    """Runs the yt-dlp binary with argv lists and strict output containment."""

    def __init__(
        self,
        binary: str = "yt-dlp",
        *,
        probe_timeout: float = 45.0,
        terminate_timeout: float = 5.0,
        max_duration: int = 0,
        max_bytes: int = 0,
        create_process: Callable[..., Awaitable[Any]] = asyncio.create_subprocess_exec,
        kill_group: Callable[[int, int], None] = os.killpg,
    ) -> None:
        self.binary = binary
        self.probe_timeout = float(probe_timeout)
        self.terminate_timeout = float(terminate_timeout)
        self.max_duration = int(max_duration)
        self.max_bytes = int(max_bytes)
        self._create_process = create_process
        self._kill_group = kill_group

    async def probe(self, url: str) -> MediaMetadata:
        args = [
            self.binary,
            "--dump-single-json",
            "--no-playlist",
            "--no-warnings",
            "--",
            url,
        ]
        logger.debug("probing media metadata")
        process = await self._create_process(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        try:
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=self.probe_timeout
            )
        except TimeoutError as exc:
            await self._terminate(process)
            raise YtDlpError("yt-dlp metadata probe timed out") from exc
        if process.returncode != 0:
            detail = (stderr or b"").decode("utf-8", "replace").strip()[:500]
            raise YtDlpError(f"yt-dlp metadata probe failed: {detail or 'no details'}")
        try:
            payload = json.loads((stdout or b"").decode("utf-8", "replace"))
        except ValueError as exc:
            raise YtDlpError("yt-dlp returned invalid metadata JSON") from exc
        metadata = parse_metadata(payload, url)
        if self.max_duration and metadata.duration and metadata.duration > self.max_duration:
            raise YtDlpError(
                f"media duration {metadata.duration}s exceeds the configured "
                f"{self.max_duration}s limit"
            )
        return metadata

    async def download(
        self,
        url: str,
        choice: FormatChoice,
        job_id: str,
        out_dir: Path,
        *,
        on_progress: Callable[[DownloadProgress], Any] | None = None,
        cancel_event: asyncio.Event | None = None,
    ) -> Path:
        directory = Path(out_dir).resolve()
        directory.mkdir(parents=True, exist_ok=True)
        args = build_download_args(
            self.binary,
            url,
            choice,
            job_id,
            directory,
            max_bytes=self.max_bytes,
            max_duration=self.max_duration,
        )
        logger.debug("starting yt-dlp download id=%s format=%s", job_id, choice.key)
        process = await self._create_process(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            start_new_session=True,
        )
        reported: Path | None = None
        try:
            assert process.stdout is not None
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    await self._terminate(process)
                    raise YtDlpCancelled("media download cancelled")
                raw = await process.stdout.readline()
                if not raw:
                    break
                line = raw.decode("utf-8", "replace").strip()
                if line.startswith(PROGRESS_PREFIX):
                    progress = parse_progress_line(line)
                    if progress is not None and on_progress is not None:
                        result = on_progress(progress)
                        if inspect.isawaitable(result):
                            await result
                elif line.startswith(FILE_PREFIX):
                    candidate = line[len(FILE_PREFIX) :].strip()
                    if candidate:
                        reported = Path(candidate)
            returncode = await process.wait()
            stderr_bytes = await process.stderr.read() if process.stderr is not None else b""
            if returncode != 0:
                detail = stderr_bytes.decode("utf-8", "replace").strip()[:500]
                raise YtDlpError(f"yt-dlp exited with {returncode}: {detail or 'no details'}")
        except asyncio.CancelledError:
            await self._terminate(process)
            raise

        path = self._resolve_output(reported, directory, job_id)
        size = path.stat().st_size
        if self.max_bytes and size > self.max_bytes:
            with contextlib.suppress(OSError):
                path.unlink()
            raise YtDlpError(f"downloaded file exceeds the {self.max_bytes} byte limit")
        return path

    def _resolve_output(self, reported: Path | None, directory: Path, job_id: str) -> Path:
        candidates: list[Path] = []
        if reported is not None:
            candidates.append(reported)
        candidates.extend(sorted(directory.glob(f"{job_id}.*")))
        for candidate in candidates:
            try:
                resolved = candidate.resolve(strict=True)
            except OSError:
                continue
            if not resolved.is_relative_to(directory):
                raise YtDlpError("yt-dlp wrote outside the download directory")
            if resolved.is_file() and resolved.suffix != ".part":
                return resolved
        raise YtDlpError("yt-dlp completed without producing a file")

    async def _terminate(self, process: Any) -> None:
        pid = getattr(process, "pid", None)
        if pid:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                self._kill_group(pid, signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), timeout=self.terminate_timeout)
        except (TimeoutError, ProcessLookupError):
            if pid:
                with contextlib.suppress(ProcessLookupError, PermissionError):
                    self._kill_group(pid, signal.SIGKILL)
            with contextlib.suppress(Exception):
                await process.wait()


def eta_for(progress: DownloadProgress, total: int | None = None) -> int | None:
    if progress.eta_seconds is not None:
        return progress.eta_seconds
    return compute_eta(total or progress.total_bytes or 0, progress.downloaded_bytes, progress.speed_bps)
