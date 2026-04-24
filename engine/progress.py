"""Human-readable download progress with edit throttling and safe truncation."""

from __future__ import annotations

import html
import time
from collections.abc import Callable
from dataclasses import dataclass

TELEGRAM_MESSAGE_LIMIT = 4096
BAR_FILLED = "█"
BAR_EMPTY = "░"

_STATE_LABELS = {
    "queued": "Queued",
    "active": "Downloading",
    "paused": "Paused",
    "completed": "Completed",
    "failed": "Failed",
    "cancelled": "Cancelled",
}


def format_bytes(value: int | float | None) -> str:
    """Format a byte count using binary units."""

    if value is None:
        return "—"
    amount = max(0.0, float(value))
    if amount < 1024:
        return f"{int(amount)} B"
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        amount /= 1024.0
        if amount < 1024 or unit == "TiB":
            return f"{amount:.1f} {unit}"
    return f"{amount:.1f} TiB"


def format_speed(bits_per_second: int | float | None) -> str:
    """Format a transfer rate in bytes per second."""

    if bits_per_second is None:
        return "—"
    if float(bits_per_second) <= 0:
        return "0 B/s"
    return f"{format_bytes(bits_per_second)}/s"


def format_eta(seconds: int | float | None) -> str:
    """Format an ETA without ever rendering a negative duration."""

    if seconds is None:
        return "—"
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        minutes, secs = divmod(total, 60)
        return f"{minutes}m {secs:02d}s"
    hours, remainder = divmod(total, 3600)
    minutes, _ = divmod(remainder, 60)
    return f"{hours}h {minutes:02d}m"


def compute_percent(completed: int | float, total: int | float) -> float:
    """Return a clamped percentage, or 0 when the total is unknown."""

    if total is None or float(total) <= 0:
        return 0.0
    return max(0.0, min(100.0, float(completed) / float(total) * 100.0))


def compute_eta(total: int, completed: int, speed: int | float | None) -> int | None:
    """Derive an ETA when the engine does not report one."""

    if not speed or float(speed) <= 0 or total <= 0:
        return None
    remaining = max(0, int(total) - int(completed))
    return int(remaining / float(speed))


def progress_bar(percent: float, width: int = 12) -> str:
    """Render a fixed-width bar that is safe for Telegram HTML."""

    width = max(4, min(30, int(width)))
    clamped = max(0.0, min(100.0, float(percent)))
    filled = int(round(clamped / 100.0 * width))
    return f"{BAR_FILLED * filled}{BAR_EMPTY * (width - filled)}"


def safe_truncate(text: str, limit: int = TELEGRAM_MESSAGE_LIMIT) -> str:
    """Trim text to a Telegram-safe length, preserving the closing suffix."""

    if limit < 8:
        raise ValueError("limit is too small")
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def is_message_not_modified(error_text: str) -> bool:
    """Return True for Telegram's harmless 'message is not modified' error."""

    return "message is not modified" in (error_text or "").lower()


@dataclass(slots=True)
class JobProgress:
    """Everything needed to render one status message."""

    title: str
    engine: str
    state: str
    total_bytes: int = 0
    completed_bytes: int = 0
    speed_bps: int = 0
    eta_seconds: int | None = None
    connections: int = 0
    free_bytes: int | None = None
    error: str | None = None


def render_progress(progress: JobProgress) -> str:
    """Render the single self-updating Telegram status message."""

    state = progress.state if progress.state in _STATE_LABELS else progress.state
    label = _STATE_LABELS.get(state, state)
    percent = compute_percent(progress.completed_bytes, progress.total_bytes)
    eta = progress.eta_seconds
    if eta is None:
        eta = compute_eta(progress.total_bytes, progress.completed_bytes, progress.speed_bps)

    lines = [
        f"<b>{html.escape(progress.title)}</b>",
        f"State: <b>{html.escape(label)}</b> · Engine: {html.escape(progress.engine)}",
    ]

    if progress.state == "queued":
        lines.append("Waiting for a free download slot…")
    elif progress.state == "paused":
        lines.append("Paused by the operator. Resume when you are ready.")
    elif progress.state == "failed":
        detail = html.escape((progress.error or "The engine reported a failure.")[:300])
        lines.append(f"Error: {detail}")
    elif progress.state == "cancelled":
        lines.append("This download was cancelled.")
    else:
        lines.append(f"<code>{progress_bar(percent)}</code> {percent:.1f}%")

    if progress.total_bytes > 0:
        size_line = (
            f"{format_bytes(progress.completed_bytes)} / {format_bytes(progress.total_bytes)}"
        )
        if progress.state in {"active", "paused", "completed"}:
            size_line += f" · {format_speed(progress.speed_bps)}"
            if progress.state == "active":
                size_line += f" · ETA {format_eta(eta)}"
        lines.append(size_line)
    elif progress.completed_bytes > 0:
        lines.append(f"Downloaded {format_bytes(progress.completed_bytes)}")

    if progress.state in {"active", "paused"} and progress.connections:
        lines.append(f"Connections: {progress.connections}")
    if progress.free_bytes is not None:
        lines.append(f"Free disk: {format_bytes(progress.free_bytes)}")
    if progress.state == "completed":
        lines.append("The file is ready. Use the Open button for a time-limited link.")

    return safe_truncate("\n".join(lines))


class ProgressThrottle:
    """Allow an edit at most once per interval, with an explicit force path."""

    def __init__(self, interval: float, clock: Callable[[], float] = time.monotonic) -> None:
        if interval < 0:
            raise ValueError("interval must not be negative")
        self.interval = float(interval)
        self._clock = clock
        self._last = float("-inf")

    def ready(self, *, force: bool = False) -> bool:
        now = self._clock()
        if force or now - self._last >= self.interval:
            self._last = now
            return True
        return False

    def reset(self) -> None:
        self._last = float("-inf")

    def remaining(self) -> float:
        return max(0.0, self.interval - (self._clock() - self._last))
