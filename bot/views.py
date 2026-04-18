"""Pure HTML text renderers for bot messages."""

from __future__ import annotations

from html import escape

from config import Settings
from db.models import DownloadRecord
from engine.disk import DiskGuard, DiskUsage
from engine.progress import format_bytes, format_eta, format_speed, safe_truncate
from engine.ytdlp_runner import FormatChoice, MediaMetadata

PAGE_SIZE = 5

_STATE_TEXT = {
    "queued": "Queued",
    "active": "Downloading",
    "paused": "Paused",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
}

_KIND_TEXT = {
    "http_file": "HTTP file",
    "magnet": "Magnet",
    "torrent": "Torrent file",
    "media": "Media page",
}


def state_label(state: str) -> str:
    return _STATE_TEXT.get(state, state)


def escape_text(text: str) -> str:
    return escape(str(text))


def safe_title(title: str, limit: int = 120) -> str:
    text = " ".join(str(title).split())
    if len(text) > limit:
        text = text[: limit - 1].rstrip() + "…"
    return escape(text)


def format_duration(seconds: int | None) -> str:
    if not seconds or seconds <= 0:
        return "unknown"
    if seconds < 3600:
        minutes, secs = divmod(int(seconds), 60)
        return f"{minutes}m {secs:02d}s"
    hours, remainder = divmod(int(seconds), 3600)
    minutes, _ = divmod(remainder, 60)
    return f"{hours}h {minutes:02d}m"


def render_welcome() -> str:
    return (
        "<b>Download console</b>\n"
        "A private remote for your home server. Paste a direct HTTP(S) file, "
        "magnet link, .torrent URL, or a media page such as YouTube.\n\n"
        "Use /download &lt;url&gt; or simply paste a link. Commands: /help"
    )


def render_help(*, is_admin: bool) -> str:
    lines = [
        "<b>Commands</b>",
        "/download &lt;url&gt; — queue a file, magnet, torrent, or media page",
        "/queue [page] — active downloads",
        "/status &lt;id&gt; — details, progress, and errors",
        "/cancel [id] — cancel one job or pick from the active queue",
        "/disk — free space and safety thresholds",
        "/history [page] — completed, failed, and cancelled jobs",
        "/help — this message",
    ]
    if is_admin:
        lines.append("/cleanup — admin: remove expired completed files")
    lines.extend(
        [
            "",
            "<b>Buttons</b>",
            "Pause / Resume only apply to aria2 jobs; media downloads can be cancelled.",
            "Open appears when a file is complete and links are one-time by default.",
            "Paste up to eight HTTP mirrors on one line to queue them together.",
        ]
    )
    return "\n".join(lines)


def render_disk(usage: DiskUsage, guard: DiskGuard, *, active_jobs: int = 0) -> str:
    level = guard.level(usage)
    verdict = {
        "ok": "Healthy",
        "warn": "Warning: disk is filling up",
        "critical": "Critical: new downloads may be blocked",
    }[level]
    return safe_truncate(
        "\n".join(
            [
                "<b>Disk</b>",
                f"Free: <b>{format_bytes(usage.free)}</b> of {format_bytes(usage.total)} "
                f"({usage.free_percent:.1f}%)",
                f"Used: {format_bytes(usage.used)}",
                f"State: {verdict}",
                f"New jobs blocked below: {format_bytes(guard.min_free_bytes)} free",
                f"Safety reserve: {format_bytes(guard.min_free_after_bytes)}",
                f"Active jobs: {active_jobs}",
                "",
                "Completed files are only removed by an explicit cleanup run or the "
                "configured retention job. Active downloads are never touched.",
            ]
        )
    )


def render_queue(records: list[DownloadRecord], page: int, total: int) -> str:
    header = f"<b>Active queue</b> — page {page + 1}, {total} job{'s' if total != 1 else ''}"
    if not records:
        return (
            header
            + "\n\nNothing is downloading. Paste a link or use /download &lt;url&gt;."
        )
    lines = [header, ""]
    for record in records:
        lines.append(
            f"<code>{record.short_id}</code> · <b>{safe_title(record.title)}</b>\n"
            f"   {state_label(record.state)} · {record.percent:.1f}% · "
            f"{format_bytes(record.completed_bytes)} / {format_bytes(record.total_bytes)}"
        )
    return safe_truncate("\n".join(lines))


def render_history(records: list[DownloadRecord], page: int, total: int) -> str:
    header = f"<b>History</b> — page {page + 1}, {total} job{'s' if total != 1 else ''}"
    if not records:
        return header + "\n\nNo finished downloads yet."
    lines = [header, ""]
    for record in records:
        stamp = record.finished_at.strftime("%Y-%m-%d %H:%M UTC") if record.finished_at else "—"
        lines.append(
            f"<code>{record.short_id}</code> · <b>{safe_title(record.title)}</b>\n"
            f"   {state_label(record.state)} · {format_bytes(record.completed_bytes)} · {stamp}"
        )
    return safe_truncate("\n".join(lines))


def render_status(record: DownloadRecord) -> str:
    lines = [
        f"<b>{safe_title(record.title)}</b>",
        f"ID: <code>{record.id}</code>",
        f"Source: {_KIND_TEXT.get(record.kind, record.kind)} · "
        f"Engine: {'yt-dlp' if record.engine == 'ytdlp' else 'aria2'}",
        f"State: <b>{state_label(record.state)}</b>",
    ]
    if record.format_label:
        lines.append(f"Format: {escape(record.format_label)}")
    if record.total_bytes:
        lines.append(
            f"Progress: {record.percent:.1f}% · {format_bytes(record.completed_bytes)} / "
            f"{format_bytes(record.total_bytes)}"
        )
        if record.state == "active":
            lines.append(
                f"Speed: {format_speed(record.speed_bps)} · ETA: "
                f"{format_eta(int((record.total_bytes - record.completed_bytes) / record.speed_bps) if record.speed_bps else None)}"
            )
    elif record.completed_bytes:
        lines.append(f"Downloaded: {format_bytes(record.completed_bytes)}")
    if record.connections:
        lines.append(f"Connections: {record.connections}")
    if record.file_path:
        lines.append(f"File: <code>{escape(record.file_path.rsplit('/', 1)[-1])}</code>")
    lines.append(f"Created: {record.created_at.strftime('%Y-%m-%d %H:%M UTC')}")
    if record.finished_at:
        lines.append(f"Finished: {record.finished_at.strftime('%Y-%m-%d %H:%M UTC')}")
    if record.error:
        lines.append(f"Error: {escape(record.error[:300])}")
    return safe_truncate("\n".join(lines))


def render_format_picker(
    metadata: MediaMetadata, choices: list[FormatChoice], *, free_bytes: int | None
) -> str:
    lines = [
        f"<b>{safe_title(metadata.title)}</b>",
        f"Duration: {format_duration(metadata.duration)}"
        + (" · live stream" if metadata.is_live else ""),
        "",
        "<b>Choose a format</b>",
    ]
    for choice in choices:
        if not choice.available:
            lines.append(f"{choice.title} — not available")
            continue
        size = format_bytes(choice.filesize) if choice.filesize else "size unknown"
        lines.append(f"{choice.title} — {size}")
    if free_bytes is not None:
        lines.append(f"\nFree disk: {format_bytes(free_bytes)}")
    return safe_truncate("\n".join(lines))


def render_confirmation(
    *,
    title: str,
    kind: str,
    destination: str,
    free_bytes: int,
    expected_bytes: int | None,
    mirror_count: int = 1,
) -> str:
    lines = [
        "<b>Confirm download</b>",
        f"Title: {safe_title(title)}",
        f"Type: {_KIND_TEXT.get(kind, kind)}",
        f"Destination: <code>{escape(destination)}</code>",
    ]
    if mirror_count > 1:
        lines.append(f"Mirrors: {mirror_count}")
    if expected_bytes:
        lines.append(f"Estimated size: {format_bytes(expected_bytes)}")
    lines.append(f"Free disk: {format_bytes(free_bytes)}")
    lines.append("")
    lines.append("The job is queued after you press Start.")
    return safe_truncate("\n".join(lines))


def render_cleanup_preview(
    *, count: int, total_bytes: int, ttl_hours: int, target_free: int
) -> str:
    if count == 0:
        return (
            "<b>Cleanup</b>\n"
            f"No completed files are older than {ttl_hours}h. Nothing to remove."
        )
    return safe_truncate(
        "\n".join(
            [
                "<b>Cleanup</b>",
                f"{count} completed file{'s' if count != 1 else ''} older than {ttl_hours}h "
                f"({format_bytes(total_bytes)}).",
                f"Removal stops once free space reaches {format_bytes(target_free)}.",
                "Active downloads are never removed. This action cannot be undone.",
            ]
        )
    )


def render_cleanup_result(removed: int, bytes_freed: int, skipped: int) -> str:
    return (
        "<b>Cleanup complete</b>\n"
        f"Removed {removed} file{'s' if removed != 1 else ''} "
        f"({format_bytes(bytes_freed)}); skipped {skipped}."
    )


def render_cancel_prompt(records: list[DownloadRecord]) -> str:
    if not records:
        return "Nothing is active, so there is nothing to cancel. /queue shows recent jobs."
    return (
        "<b>Cancel a download</b>\n"
        "Choose a job below. Ownership is checked again when you press a button."
    )


def render_settings_summary(settings: Settings) -> str:
    return (
        f"Download root: <code>{escape(str(settings.download_dir))}</code>\n"
        f"Upload limit: {settings.telegram_upload_limit_mb} MiB · "
        f"Link TTL: {settings.link_ttl_hours}h"
    )
