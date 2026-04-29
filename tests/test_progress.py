"""Progress formatting, rendering, and edit throttling."""

from __future__ import annotations

from engine.progress import (
    JobProgress,
    ProgressThrottle,
    compute_eta,
    compute_percent,
    format_bytes,
    format_eta,
    format_speed,
    is_message_not_modified,
    progress_bar,
    render_progress,
    safe_truncate,
)


def test_format_bytes_binary_units() -> None:
    assert format_bytes(0) == "0 B"
    assert format_bytes(1023) == "1023 B"
    assert format_bytes(1024) == "1.0 KiB"
    assert format_bytes(5 * 1024**2) == "5.0 MiB"
    assert format_bytes(3 * 1024**3) == "3.0 GiB"
    assert format_bytes(None) == "—"


def test_format_speed_and_eta() -> None:
    assert format_speed(0) == "0 B/s"
    assert format_speed(1536) == "1.5 KiB/s"
    assert format_speed(None) == "—"
    assert format_eta(0) == "0s"
    assert format_eta(45) == "45s"
    assert format_eta(125) == "2m 05s"
    assert format_eta(3725) == "1h 02m"
    assert format_eta(None) == "—"


def test_compute_percent_and_eta_are_clamped() -> None:
    assert compute_percent(50, 200) == 25.0
    assert compute_percent(500, 100) == 100.0
    assert compute_percent(10, 0) == 0.0
    assert compute_eta(1000, 400, 100) == 6
    assert compute_eta(1000, 400, 0) is None


def test_progress_bar_is_fixed_width() -> None:
    assert len(progress_bar(0)) == 12
    assert progress_bar(0).count("█") == 0
    assert progress_bar(50).count("█") == 6
    assert progress_bar(100).count("█") == 12
    assert len(progress_bar(120, width=20)) == 20


def test_safe_truncate_respects_limit() -> None:
    text = "x" * 100
    trimmed = safe_truncate(text, 20)
    assert len(trimmed) == 20
    assert trimmed.endswith("…")
    assert safe_truncate("short", 20) == "short"


def test_render_progress_contains_state_and_metrics() -> None:
    text = render_progress(
        JobProgress(
            title="<Movie> & Friends",
            engine="aria2",
            state="active",
            total_bytes=2 * 1024**3,
            completed_bytes=1024**3,
            speed_bps=1024**2,
            connections=8,
            free_bytes=10 * 1024**3,
        )
    )
    assert "&lt;Movie&gt; &amp; Friends" in text
    assert "Downloading" in text
    assert "50.0%" in text
    assert "1.0 GiB / 2.0 GiB" in text
    assert "1.0 MiB/s" in text
    assert "Connections: 8" in text
    assert "Free disk: 10.0 GiB" in text


def test_render_failed_and_queued_states() -> None:
    failed = render_progress(
        JobProgress(title="broken", engine="yt-dlp", state="failed", error="boom")
    )
    assert "Error: boom" in failed
    queued = render_progress(JobProgress(title="waiting", engine="aria2", state="queued"))
    assert "Waiting for a free download slot" in queued


class FakeClock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_progress_throttle_rate_limits_edits() -> None:
    clock = FakeClock()
    throttle = ProgressThrottle(2.5, clock)
    assert throttle.ready() is True
    assert throttle.ready() is False
    clock.now += 1.0
    assert throttle.ready() is False
    clock.now += 2.0
    assert throttle.ready() is True
    assert throttle.ready(force=True) is True
    assert throttle.remaining() >= 0


def test_message_not_modified_detection() -> None:
    assert is_message_not_modified("Bad Request: message is not modified: specified new message")
    assert not is_message_not_modified("Bad Request: message to edit not found")
