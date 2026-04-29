"""Download coordination with scripted engines and a real database."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from config import Settings
from db.models import DownloadRecord
from engine.aria2_rpc import Aria2Error, Aria2File, Aria2Status
from engine.disk import DiskGuard
from engine.manager import (
    DownloadManager,
    DownloadNotFound,
    DownloadRejected,
    DownloadStateError,
)
from engine.ytdlp_runner import (
    DownloadProgress,
    FormatChoice,
    MediaFormat,
    MediaMetadata,
    YtDlpError,
)
from web.temp_links import SignedLinkService


def make_status(state: str, *, total=1000, completed=500, speed=100, path="/data/file.bin"):
    return Aria2Status(
        gid="0123456789abcdef",
        status=state,
        total_length=total,
        completed_length=completed,
        download_speed=speed,
        connections=4,
        files=[Aria2File(index=1, path=path, length=total, completed_length=completed)]
        if path
        else [],
    )


class FakeAria2:
    def __init__(self) -> None:
        self.added: list[tuple] = []
        self.torrents: list[tuple] = []
        self.statuses: list[Aria2Status] = []
        self.paused: list[str] = []
        self.unpaused: list[str] = []
        self.removed: list[str] = []
        self.fail_status: Exception | None = None

    async def add_uri(self, uris, options):
        self.added.append((list(uris), dict(options)))
        return "0123456789abcdef"

    async def add_torrent(self, payload, options):
        self.torrents.append((payload, dict(options)))
        return "0123456789abcdef"

    async def tell_status(self, gid):
        if self.fail_status:
            raise self.fail_status
        if len(self.statuses) > 1:
            return self.statuses.pop(0)
        return self.statuses[0]

    async def pause(self, gid):
        self.paused.append(gid)
        return gid

    async def unpause(self, gid):
        self.unpaused.append(gid)
        return gid

    async def remove(self, gid):
        self.removed.append(gid)
        return gid


class FakeYtdlp:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.probed: list[str] = []
        self.downloads: list[tuple] = []
        self.fail: Exception | None = None

    async def probe(self, url):
        self.probed.append(url)
        return MediaMetadata(
            url=url,
            title="Sample Video",
            duration=90,
            formats=[MediaFormat(height=1080, ext="mp4", filesize=1000)],
        )

    async def download(self, url, choice, job_id, out_dir, *, on_progress=None, cancel_event=None):
        if self.fail:
            raise self.fail
        self.downloads.append((url, choice.key, job_id))
        if on_progress:
            result = on_progress(
                DownloadProgress(
                    downloaded_bytes=900, total_bytes=1000, speed_bps=50, eta_seconds=2
                )
            )
            if hasattr(result, "__await__"):
                await result
        path = Path(out_dir) / f"{job_id}.mp4"
        path.write_bytes(b"video-bytes")
        return path


class FakeSink:
    def __init__(self) -> None:
        self.updates: list[tuple[DownloadRecord, str]] = []
        self.finished_calls: list[tuple[DownloadRecord, str | None]] = []

    async def update(self, record, text):
        self.updates.append((record, text))

    async def finished(self, record, link_url):
        self.finished_calls.append((record, link_url))


@pytest.fixture
def manager_env(settings, store, tmp_path):
    settings.download_dir.mkdir(parents=True, exist_ok=True)
    guard = DiskGuard(
        settings.download_dir,
        min_free_bytes=0,
        min_free_after_bytes=0,
        usage_fn=lambda path: SimpleNamespace(
            total=100 * 1024**3, used=50 * 1024**3, free=50 * 1024**3
        ),
    )
    links = SignedLinkService(settings.link_secret, settings.web_base_url)
    aria2 = FakeAria2()
    ytdlp = FakeYtdlp(settings)
    torrents = {"payload": b"d8:announce4:http4:teste"}

    async def fetcher(url):
        return torrents["payload"]

    sleeps: list[float] = []

    async def sleep(seconds):
        sleeps.append(seconds)

    async def public_resolver(host: str):
        return {"93.184.216.34"}

    manager = DownloadManager(
        settings,
        store,
        aria2,
        ytdlp,
        guard,
        links,
        fetcher=fetcher,
        resolver=public_resolver,
        sleep=sleep,
        clock=lambda: 0.0,
    )
    return SimpleNamespace(
        manager=manager,
        aria2=aria2,
        ytdlp=ytdlp,
        links=links,
        guard=guard,
        sleeps=sleeps,
        torrents=torrents,
    )


async def create_active(store, job_id="managerjob01", *, engine="aria2", gid="0123456789abcdef"):
    record = DownloadRecord(
        id=job_id,
        user_id=1001,
        chat_id=1001,
        source_url="https://example.com/file.bin",
        kind="http_file",
        engine=engine,
        title="Managed job",
        state="active",
        engine_gid=gid if engine == "aria2" else None,
    )
    await store.downloads.create(record)
    return record


async def test_enqueue_http_creates_record_and_options(manager_env, store, settings) -> None:
    record = await manager_env.manager.enqueue_http(
        user_id=1001,
        chat_id=1001,
        urls=["https://example.com/file.zip?x=1"],
        title="Archive",
    )
    assert record.engine == "aria2"
    assert record.engine_gid == "0123456789abcdef"
    assert record.title == "Archive"
    urls, options = manager_env.aria2.added[0]
    assert urls == ["https://example.com/file.zip?x=1"]
    assert options["dir"] == str(settings.download_dir.resolve())
    assert options["out"].startswith(record.id)
    assert options["split"] == "4"
    assert await store.downloads.get_for_user(record.id, 1001) is not None


async def test_enqueue_magnet_uses_add_uri(manager_env, store) -> None:
    url = "magnet:?xt=urn:btih:" + "b" * 40 + "&dn=Example"
    record = await manager_env.manager.enqueue_magnet(
        user_id=1001, chat_id=1001, url=url, title="Magnet"
    )
    assert record.kind == "magnet"
    assert record.title == "Magnet"
    urls, options = manager_env.aria2.added[0]
    assert urls == [url]
    assert options["seed-time"] == "0"


async def test_private_resolving_hostname_is_rejected(manager_env) -> None:
    async def private_resolver(host: str):
        return {"10.0.0.5"}

    manager_env.manager._resolver = private_resolver
    with pytest.raises(DownloadRejected) as excinfo:
        await manager_env.manager.enqueue_http(
            user_id=1001, chat_id=1001, urls=["https://downloads.example.com/file.zip"]
        )
    assert "private address" in str(excinfo.value)
    assert not manager_env.aria2.added


async def test_torrent_redirect_to_loopback_is_blocked(manager_env) -> None:
    import httpx

    requests: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return httpx.Response(
            302, headers={"location": "http://127.0.0.1/evil.torrent"}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    manager_env.manager._http_client = client
    try:
        with pytest.raises(DownloadRejected):
            await manager_env.manager._fetch_torrent("https://example.com/a.torrent")
    finally:
        await client.aclose()
    assert requests == ["https://example.com/a.torrent"]


async def test_torrent_stream_cap_is_enforced(manager_env, monkeypatch) -> None:
    import httpx

    import engine.manager as manager_module

    monkeypatch.setattr(manager_module, "MAX_TORRENT_BYTES", 10)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 11)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    manager_env.manager._http_client = client
    try:
        with pytest.raises(DownloadRejected):
            await manager_env.manager._fetch_torrent("https://example.com/a.torrent")
    finally:
        await client.aclose()


async def test_enqueue_http_rejects_when_disk_is_low(manager_env) -> None:
    manager_env.guard.min_free_bytes = 10**15
    with pytest.raises(DownloadRejected):
        await manager_env.manager.enqueue_http(
            user_id=1001, chat_id=1001, urls=["https://example.com/file.zip"]
        )
    assert not manager_env.aria2.added


async def test_enqueue_torrent_fetches_and_adds(manager_env, store) -> None:
    record = await manager_env.manager.enqueue_torrent(
        user_id=1001, chat_id=1001, url="https://example.com/linux.torrent"
    )
    assert record.kind == "torrent"
    payload, options = manager_env.aria2.torrents[0]
    assert payload.startswith(b"d8:")
    assert options["seed-time"] == "0"

    manager_env.torrents["payload"] = b"<html>not a torrent</html>"
    with pytest.raises(DownloadRejected):
        await manager_env.manager.enqueue_torrent(
            user_id=1001, chat_id=1001, url="https://example.com/bad.torrent"
        )


async def test_sync_updates_progress_and_completion(manager_env, store, tmp_path) -> None:
    record = await create_active(store)
    output = settings_path = manager_env.guard.root / "file.bin"
    output.write_bytes(b"done")
    manager_env.aria2.statuses = [make_status("active")]
    active = await manager_env.manager.sync(record.id)
    assert active.state == "active"
    assert active.completed_bytes == 500
    assert active.connections == 4

    manager_env.aria2.statuses = [make_status("complete", path=str(output))]
    completed = await manager_env.manager.sync(record.id)
    assert completed.state == "completed"
    assert completed.file_path == str(output.resolve())
    assert completed.finished_at is not None
    assert settings_path.exists()


async def test_monitor_completes_and_issues_signed_link(manager_env, store) -> None:
    record = await create_active(store)
    output = manager_env.guard.root / "file.bin"
    output.write_bytes(b"payload")
    manager_env.aria2.statuses = [
        make_status("active"),
        make_status("complete", path=str(output)),
    ]
    sink = FakeSink()
    await manager_env.manager.start_monitor(record.id, sink)
    assert sink.updates
    assert sink.finished_calls
    final, link = sink.finished_calls[-1]
    assert final.state == "completed"
    assert link is not None and "/d/" in link
    token = link.split("/d/", 1)[1]
    payload = manager_env.links.verify(token)
    assert payload.download_id == record.id
    stored = await store.links.get(payload.jti)
    assert stored is not None
    assert manager_env.sleeps


async def test_monitor_marks_engine_gid_loss_as_failed(manager_env, store) -> None:
    record = await create_active(store)
    manager_env.aria2.fail_status = Aria2Error(3, "GID not found")
    sink = FakeSink()
    await manager_env.manager.start_monitor(record.id, sink)
    final = await store.downloads.get(record.id)
    assert final.state == "failed"
    assert "no longer knows" in final.error
    assert sink.finished_calls and sink.finished_calls[-1][1] is None


async def test_pause_resume_cancel_and_ownership(manager_env, store) -> None:
    record = await create_active(store)
    paused = await manager_env.manager.pause(record.id, 1001)
    assert paused.state == "paused"
    assert manager_env.aria2.paused == [record.engine_gid]

    resumed = await manager_env.manager.resume(record.id, 1001)
    assert resumed.state == "active"
    assert manager_env.aria2.unpaused == [record.engine_gid]

    with pytest.raises(DownloadNotFound):
        await manager_env.manager.pause(record.id, 1002)

    cancelled = await manager_env.manager.cancel(record.id, 1001)
    assert cancelled.state == "cancelled"
    assert manager_env.aria2.removed == [record.engine_gid]


async def test_media_enqueue_and_monitor(manager_env, store) -> None:
    metadata = await manager_env.ytdlp.probe("https://youtube.com/watch?v=1")
    choice = FormatChoice(key="720p", label="720p MP4", ext="mp4", available=True)
    record = await manager_env.manager.enqueue_media(
        user_id=1001, chat_id=1001, metadata=metadata, choice=choice
    )
    assert record.engine == "ytdlp"
    assert record.format_key == "720p"
    sink = FakeSink()
    await manager_env.manager.start_monitor(record.id, sink)
    final = await store.downloads.get(record.id)
    assert final.state == "completed"
    assert final.file_path is not None
    assert final.total_bytes == 11
    assert final.completed_bytes == 11
    assert sink.updates
    assert sink.finished_calls[-1][1] is not None


async def test_media_cannot_pause(manager_env, store) -> None:
    record = await create_active(store, job_id="managerjob02", engine="ytdlp")
    with pytest.raises(DownloadStateError):
        await manager_env.manager.pause(record.id, 1001)


async def test_media_failure_marks_job_failed(manager_env, store) -> None:
    metadata = await manager_env.ytdlp.probe("https://youtube.com/watch?v=1")
    choice = FormatChoice(key="audio", label="Audio MP3", ext="mp3", available=True)
    record = await manager_env.manager.enqueue_media(
        user_id=1001, chat_id=1001, metadata=metadata, choice=choice
    )
    manager_env.ytdlp.fail = YtDlpError("download codec exploded")
    sink = FakeSink()
    await manager_env.manager.start_monitor(record.id, sink)
    final = await store.downloads.get(record.id)
    assert final.state == "failed"
    assert "codec exploded" in final.error
    assert sink.finished_calls[-1][1] is None


async def test_get_and_render(manager_env, store) -> None:
    record = await create_active(store)
    fetched = await manager_env.manager.get(record.id, 1001)
    assert fetched.id == record.id
    assert "Managed job" in manager_env.manager.render_text(fetched)
    with pytest.raises(DownloadNotFound):
        await manager_env.manager.get(record.id, 9999)


async def test_shutdown_cancels_monitors(manager_env, store) -> None:
    import asyncio

    record = await create_active(store)
    manager_env.aria2.statuses = [make_status("active")]
    sleeping = asyncio.Event()

    async def never(_seconds):
        sleeping.set()
        await asyncio.sleep(3600)

    manager_env.manager._sleep = never
    sink = FakeSink()
    task = manager_env.manager.start_monitor(record.id, sink)
    await asyncio.wait_for(sleeping.wait(), timeout=2)
    await manager_env.manager.shutdown()
    assert task.cancelled() or task.done()
    final = await store.downloads.get(record.id)
    assert final.state == "paused"
