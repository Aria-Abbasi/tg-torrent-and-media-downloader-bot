"""Shared fixtures, real Telegram payload builders, and a mocked Bot session."""

from __future__ import annotations

import datetime
import time
from types import SimpleNamespace
from typing import Any

import pytest
import pytest_asyncio
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.base import BaseSession
from aiogram.types import Chat, Message, Update, User

from bot.factory import build_dispatcher
from config import Settings
from db.models import DownloadRecord
from db.store import Database
from engine.disk import DiskGuard

TOKEN = "123456789:" + "A" * 35


class RecordingSession(BaseSession):
    """Capture Bot API methods instead of performing network calls."""

    def __init__(self) -> None:
        super().__init__()
        self.requests: list[Any] = []
        self._next_message_id = 500

    def _message(self, method: Any, text: str | None = None) -> Message:
        self._next_message_id += 1
        chat_id = getattr(method, "chat_id", None) or 1001
        if isinstance(chat_id, str):
            chat_id = 1001
        return Message(
            message_id=self._next_message_id,
            date=datetime.datetime.now(tz=datetime.UTC),
            chat=Chat(id=chat_id, type="private"),
            text=text,
        )

    async def make_request(self, bot: Bot, method: Any, timeout: int | None = None) -> Any:
        self.requests.append(method)
        api = getattr(method, "__api_method__", "")
        if api in {"sendMessage", "sendDocument", "editMessageText", "editMessageCaption"}:
            return self._message(method, getattr(method, "text", None))
        if api == "getMe":
            return User(id=1, is_bot=True, first_name="Test Bot", username="test_bot")
        if api in {"answerCallbackQuery", "sendChatAction", "deleteMessage"}:
            return True
        return True

    async def stream_content(self, *args: Any, **kwargs: Any):
        yield b""

    async def close(self) -> None:
        return None

    def sent_texts(self) -> list[str]:
        return [
            getattr(request, "text", "")
            for request in self.requests
            if getattr(request, "__api_method__", "") in {"sendMessage", "editMessageText"}
        ]


class MockBot(Bot):
    def __init__(self) -> None:
        self.recording = RecordingSession()
        super().__init__(
            token=TOKEN,
            session=self.recording,
            default=DefaultBotProperties(parse_mode="HTML"),
        )

    @property
    def session_recorder(self) -> RecordingSession:
        return self.recording


@pytest.fixture
def settings(tmp_path) -> Settings:
    download_dir = tmp_path / "downloads"
    download_dir.mkdir()
    return Settings(
        bot_token=TOKEN,
        allowed_user_ids="1001,1002",
        admin_user_ids="1001",
        download_dir=download_dir,
        database_path=tmp_path / "data" / "test.db",
        link_secret="s" * 40,
        admin_api_token="admin-token-1234567890",
        web_base_url="http://testserver",
        min_free_gb=0,
        min_free_after_bytes=0,
        max_download_gb=100,
        telegram_upload_limit_mb=1,
        aria2_poll_interval=0.01,
        progress_edit_interval=0.01,
        cleanup_ttl_hours=24,
        enable_web=True,
    )


@pytest_asyncio.fixture
async def store(settings: Settings):
    database = Database(settings.database_path)
    await database.connect()
    await database.initialize()
    yield database
    await database.close()


@pytest.fixture
def bot() -> MockBot:
    return MockBot()


def make_user(user_id: int = 1001) -> dict[str, Any]:
    return {"id": user_id, "is_bot": False, "first_name": "Tester", "language_code": "en"}


def make_message_update(
    text: str = "/start",
    *,
    user_id: int = 1001,
    chat_id: int = 1001,
    message_id: int = 10,
    update_id: int = 1,
) -> Update:
    return Update.model_validate(
        {
            "update_id": update_id,
            "message": {
                "message_id": message_id,
                "date": int(time.time()),
                "chat": {"id": chat_id, "type": "private"},
                "from": make_user(user_id),
                "text": text,
            },
        }
    )


def make_callback_update(
    data: str,
    *,
    user_id: int = 1001,
    chat_id: int = 1001,
    message_id: int = 11,
    update_id: int = 2,
    message_text: str = "card",
) -> Update:
    return Update.model_validate(
        {
            "update_id": update_id,
            "callback_query": {
                "id": "callback-1",
                "from": make_user(user_id),
                "chat_instance": "1234567890",
                "data": data,
                "message": {
                    "message_id": message_id,
                    "date": int(time.time()),
                    "chat": {"id": chat_id, "type": "private"},
                    "text": message_text,
                },
            },
        }
    )


class FakeManager:
    """Deterministic manager used by dispatcher tests."""

    def __init__(self, settings: Settings, store: Database) -> None:
        self.settings = settings
        self.store = store
        self.probed: list[str] = []
        self.enqueued: list[dict[str, Any]] = []
        self.monitor_calls: list[str] = []
        self.pause_calls: list[tuple[str, int]] = []
        self.cancel_calls: list[tuple[str, int]] = []
        self.fail_pause: str | None = None
        self.probe_error: Exception | None = None

    async def probe(self, url: str):
        from engine.ytdlp_runner import MediaFormat, MediaMetadata

        self.probed.append(url)
        if self.probe_error is not None:
            raise self.probe_error
        return MediaMetadata(
            url=url,
            title="Sample Video",
            duration=125,
            formats=[
                MediaFormat(format_id="137", ext="mp4", height=1080, filesize=200_000_000),
                MediaFormat(format_id="136", ext="mp4", height=720, filesize=90_000_000),
            ],
        )

    async def _create(self, **kwargs: Any) -> DownloadRecord:
        record = DownloadRecord(
            id=f"job{len(self.enqueued) + 1:09d}",
            user_id=kwargs["user_id"],
            chat_id=kwargs["chat_id"],
            source_url=kwargs.get("source_url", "https://example.com/file.zip"),
            kind=kwargs.get("kind", "http_file"),
            engine=kwargs.get("engine", "aria2"),
            title=kwargs.get("title", "Example file"),
            state="active",
            total_bytes=1000,
            completed_bytes=250,
            speed_bps=100,
        )
        await self.store.downloads.create(record)
        self.enqueued.append(kwargs)
        return record

    async def enqueue_http(self, *, user_id: int, chat_id: int, urls: list[str], title=None):
        return await self._create(
            user_id=user_id,
            chat_id=chat_id,
            urls=urls,
            title=title or "file.zip",
            source_url=urls[0],
        )

    async def enqueue_magnet(self, *, user_id: int, chat_id: int, url: str, title=None):
        return await self._create(
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            kind="magnet",
            title=title or "Magnet download",
            source_url=url,
        )

    async def enqueue_torrent(self, *, user_id: int, chat_id: int, url: str, title=None):
        return await self._create(
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            kind="torrent",
            title=title or "sample",
            source_url=url,
        )

    async def enqueue_media(self, *, user_id: int, chat_id: int, metadata, choice):
        return await self._create(
            user_id=user_id,
            chat_id=chat_id,
            kind="media",
            engine="ytdlp",
            title=metadata.title,
            source_url=metadata.url,
            choice=choice,
            metadata=metadata,
        )

    def render_text(self, record: DownloadRecord) -> str:
        return f"<b>{record.title}</b>\nState: {record.state}"

    def start_monitor(self, job_id: str, sink) -> None:
        self.monitor_calls.append(job_id)

    async def get(self, job_id: str, user_id: int) -> DownloadRecord:
        from engine.manager import DownloadNotFound

        record = await self.store.downloads.get_for_user(job_id, user_id)
        if record is None:
            raise DownloadNotFound("No download with that id belongs to you.")
        return record

    async def pause(self, job_id: str, user_id: int) -> DownloadRecord:
        from engine.manager import DownloadStateError

        self.pause_calls.append((job_id, user_id))
        if self.fail_pause:
            raise DownloadStateError(self.fail_pause)
        record = await self.get(job_id, user_id)
        await self.store.downloads.set_state(job_id, "paused")
        return await self.store.downloads.get(job_id) or record

    async def resume(self, job_id: str, user_id: int) -> DownloadRecord:
        record = await self.get(job_id, user_id)
        await self.store.downloads.set_state(job_id, "active")
        return await self.store.downloads.get(job_id) or record

    async def cancel(self, job_id: str, user_id: int) -> DownloadRecord:
        self.cancel_calls.append((job_id, user_id))
        record = await self.get(job_id, user_id)
        await self.store.downloads.set_state(job_id, "cancelled")
        return await self.store.downloads.get(job_id) or record


@pytest.fixture
def fake_manager(settings: Settings, store: Database) -> FakeManager:
    return FakeManager(settings, store)


@pytest.fixture
def disk_guard(settings: Settings) -> DiskGuard:
    return DiskGuard(
        settings.download_dir,
        min_free_bytes=0,
        min_free_after_bytes=0,
        usage_fn=lambda path: SimpleNamespace(
            total=100 * 1024**3, used=30 * 1024**3, free=70 * 1024**3
        ),
    )


@pytest.fixture
def dispatcher(settings: Settings, store: Database, fake_manager: FakeManager, disk_guard: DiskGuard) -> Dispatcher:
    return build_dispatcher(settings, store, fake_manager, disk_guard)


async def feed(dispatcher: Dispatcher, bot: Bot, update: Update):
    return await dispatcher.feed_update(bot, update)


def make_record(
    *,
    job_id: str = "aaaaaaaaaaaa",
    user_id: int = 1001,
    chat_id: int = 1001,
    title: str = "Example download",
    state: str = "active",
    **overrides: Any,
) -> DownloadRecord:
    values: dict[str, Any] = {
        "id": job_id,
        "user_id": user_id,
        "chat_id": chat_id,
        "source_url": "https://example.com/file.zip",
        "kind": "http_file",
        "engine": "aria2",
        "title": title,
        "state": state,
        "total_bytes": 1000,
        "completed_bytes": 250,
        "speed_bps": 100,
    }
    values.update(overrides)
    return DownloadRecord(**values)
