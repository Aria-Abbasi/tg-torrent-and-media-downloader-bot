"""yt-dlp metadata, format mapping, argv construction, and process lifecycle."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from engine.ytdlp_runner import (
    DownloadProgress,
    FormatChoice,
    YtDlpCancelled,
    YtDlpError,
    YtDlpRunner,
    build_download_args,
    choice_by_key,
    format_choices,
    parse_metadata,
    parse_progress_line,
    sanitize_filename,
    selector_for,
)

METADATA = {
    "title": "A <Sample> Video",
    "duration": 125,
    "thumbnail": "https://example.com/thumb.jpg",
    "formats": [
        {"format_id": "137", "ext": "mp4", "height": 1080, "filesize": 200_000_000, "tbr": 1200},
        {"format_id": "136", "ext": "mp4", "height": 720, "filesize": 90_000_000, "tbr": 800},
        {"format_id": "140", "ext": "m4a", "vcodec": "none", "acodec": "aac", "tbr": 128},
    ],
}


def test_parse_metadata_fields_and_heights() -> None:
    metadata = parse_metadata(METADATA, "https://youtube.com/watch?v=x")
    assert metadata.title == "A <Sample> Video"
    assert metadata.duration == 125
    assert metadata.heights == [1080, 720]
    assert metadata.thumbnail == "https://example.com/thumb.jpg"
    assert metadata.estimate_size(1080) == 200_000_000
    assert metadata.estimate_size(None) is not None


def test_format_choices_filter_unavailable_quality() -> None:
    metadata = parse_metadata(METADATA, "u")
    choices = format_choices(metadata)
    assert [choice.key for choice in choices] == ["1080p", "720p", "audio"]
    assert all(choice.available for choice in choices)

    low = parse_metadata(
        {"title": "low", "formats": [{"height": 480, "ext": "mp4"}], "duration": 10}, "u"
    )
    low_choices = {choice.key: choice for choice in format_choices(low)}
    assert low_choices["1080p"].available is False
    assert low_choices["720p"].available is False
    assert low_choices["audio"].available is True


def test_build_download_args_is_shell_free_and_contains_format(tmp_path) -> None:
    args = build_download_args(
        "yt-dlp", "https://example.com/watch?v=1", choice_by_key("1080p"), "abc123", tmp_path
    )
    assert isinstance(args, list)
    assert args[0] == "yt-dlp"
    assert args[-1] == "https://example.com/watch?v=1"
    assert args[-2] == "--"
    assert "bestvideo[height<=1080]" in " ".join(args)
    assert "--merge-output-format" in args
    assert "mp4" in args
    assert str(tmp_path / "abc123.%(ext)s") in args
    audio = build_download_args("yt-dlp", "u", choice_by_key("audio"), "job", tmp_path)
    assert "--extract-audio" in audio
    assert "--audio-format" in audio
    assert "mp3" in audio


def test_invalid_format_key_is_rejected() -> None:
    with pytest.raises(ValueError):
        choice_by_key("4k")
    with pytest.raises(ValueError):
        build_download_args(
            "yt-dlp",
            "u",
            FormatChoice(key="evil", label="x", ext="mp4", available=True),
            "j",
            Path("."),
        )
    assert selector_for("720p").startswith("bestvideo[height<=720]")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("../../etc/passwd", "____etc_passwd"),
        ("a/b\\c", "a_b_c"),
        ("  ..  ", "download"),
        ("normal title.mp4", "normal title.mp4"),
    ],
)
def test_sanitize_filename(raw: str, expected: str) -> None:
    assert sanitize_filename(raw) == expected


def test_sanitize_filename_truncates_preserving_suffix() -> None:
    name = sanitize_filename("x" * 300 + ".mp4", max_length=40)
    assert len(name) <= 40
    assert name.endswith(".mp4")


def test_parse_progress_line() -> None:
    progress = parse_progress_line("PROGRESS|500|1000|50|10")
    assert progress == DownloadProgress(
        downloaded_bytes=500, total_bytes=1000, speed_bps=50, eta_seconds=10
    )
    assert progress.percent == 50.0
    partial = parse_progress_line("PROGRESS|100|NA|NA|NA")
    assert partial is not None
    assert partial.total_bytes is None
    assert parse_progress_line("random output") is None
    assert parse_progress_line("PROGRESS|bad") is None


class FakeStream:
    def __init__(self, lines: list[bytes], data: bytes = b"") -> None:
        self.lines = list(lines)
        self.data = data

    async def readline(self) -> bytes:
        return self.lines.pop(0) if self.lines else b""

    async def read(self) -> bytes:
        return self.data


class FakeProcess:
    def __init__(self, *, stdout_data=b"", lines=None, stderr=b"", returncode=0) -> None:
        self.pid = 4321
        self.returncode = returncode
        self.stdout = FakeStream(lines or [], stdout_data)
        self.stderr = FakeStream([], stderr)
        self.killed = False

    async def communicate(self):
        return self.stdout.data, self.stderr.data

    async def wait(self):
        return self.returncode


def fake_process_factory(process: FakeProcess, calls: list):
    async def create(*args, **kwargs):
        calls.append((args, kwargs))
        return process

    return create


async def test_probe_parses_metadata() -> None:
    process = FakeProcess(stdout_data=json.dumps(METADATA).encode())
    calls: list = []
    runner = YtDlpRunner(create_process=fake_process_factory(process, calls))
    metadata = await runner.probe("https://youtube.com/watch?v=x")
    assert metadata.title == "A <Sample> Video"
    assert calls[0][0][-1] == "https://youtube.com/watch?v=x"
    assert "--dump-single-json" in calls[0][0]
    assert calls[0][1]["start_new_session"] is True


async def test_probe_timeout_terminates_process() -> None:
    class Slow(FakeProcess):
        async def communicate(self):
            raise TimeoutError

    killed: list[int] = []
    runner = YtDlpRunner(
        probe_timeout=0.01,
        create_process=fake_process_factory(Slow(), []),
        kill_group=lambda pid, sig: killed.append(pid),
    )
    with pytest.raises(YtDlpError):
        await runner.probe("https://example.com/video")
    assert killed == [4321]


async def test_download_reports_progress_and_finds_file(tmp_path) -> None:
    job_id = "abcdef123456"
    output = tmp_path / f"{job_id}.mp4"
    output.write_bytes(b"video")
    lines = [
        b"PROGRESS|500|1000|50|10\n",
        f"FILE:{output}\n".encode(),
    ]
    process = FakeProcess(lines=lines)
    runner = YtDlpRunner(create_process=fake_process_factory(process, []))
    events: list[DownloadProgress] = []
    path = await runner.download(
        "https://example.com/video",
        choice_by_key("720p"),
        job_id,
        tmp_path,
        on_progress=events.append,
    )
    assert path == output.resolve()
    assert events[0].downloaded_bytes == 500


async def test_download_cancel_terminates_process(tmp_path) -> None:
    job_id = "abcdef123456"
    (tmp_path / f"{job_id}.mp4").write_bytes(b"video")
    process = FakeProcess(lines=[b"PROGRESS|1|2|1|1\n"])
    killed: list[int] = []
    cancel = asyncio.Event()
    cancel.set()
    runner = YtDlpRunner(
        create_process=fake_process_factory(process, []),
        kill_group=lambda pid, sig: killed.append(pid),
    )
    with pytest.raises(YtDlpCancelled):
        await runner.download(
            "https://example.com/video",
            choice_by_key("720p"),
            job_id,
            tmp_path,
            cancel_event=cancel,
        )
    assert killed == [4321]


async def test_download_failure_and_path_escape(tmp_path) -> None:
    job_id = "abcdef123456"
    runner = YtDlpRunner(
        create_process=fake_process_factory(FakeProcess(returncode=1, stderr=b"boom"), [])
    )
    with pytest.raises(YtDlpError) as excinfo:
        await runner.download(
            "https://example.com/video", choice_by_key("720p"), job_id, tmp_path
        )
    assert "boom" in str(excinfo.value)

    outside = tmp_path.parent / "outside.mp4"
    outside.write_bytes(b"x")
    process = FakeProcess(lines=[f"FILE:{outside}\n".encode()])
    runner = YtDlpRunner(create_process=fake_process_factory(process, []))
    with pytest.raises(YtDlpError):
        await runner.download(
            "https://example.com/video", choice_by_key("720p"), job_id, tmp_path
        )


async def test_download_without_output_is_an_error(tmp_path) -> None:
    runner = YtDlpRunner(create_process=fake_process_factory(FakeProcess(), []))
    with pytest.raises(YtDlpError):
        await runner.download(
            "https://example.com/video", choice_by_key("audio"), "missingjob", tmp_path
        )
