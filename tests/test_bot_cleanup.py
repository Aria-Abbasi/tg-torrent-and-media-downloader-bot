"""Admin-only cleanup command, callback guard, and removal."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

from conftest import feed, make_callback_update, make_message_update

from bot.factory import build_dispatcher
from db.models import DownloadRecord, utcnow
from engine.disk import DiskGuard


def _last(method_name: str, bot):
    matches = [r for r in bot.session_recorder.requests if r.__api_method__ == method_name]
    assert matches
    return matches[-1]


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _answers(bot):
    return [
        request
        for request in bot.session_recorder.requests
        if request.__api_method__ == "answerCallbackQuery"
    ]


def build_cleanup_dispatcher(settings, store, fake_manager):
    disk = DiskGuard(
        settings.download_dir,
        min_free_bytes=10 * 1024**3,
        usage_fn=lambda path: SimpleNamespace(
            total=100 * 1024**3, used=100 * 1024**3, free=0
        ),
    )
    return build_dispatcher(settings, store, fake_manager, disk)


async def add_completed(settings, store, *, job_id="cleanupjob01", name="old.bin") -> str:
    path = settings.download_dir / name
    path.write_bytes(b"x" * 32)
    await store.downloads.create(
        DownloadRecord(
            id=job_id,
            user_id=1001,
            chat_id=1001,
            source_url="https://example.com/old.bin",
            kind="http_file",
            engine="aria2",
            title="Old download",
            state="completed",
            total_bytes=32,
            completed_bytes=32,
            file_path=str(path),
            finished_at=utcnow() - timedelta(days=5),
        )
    )
    return str(path)


async def test_cleanup_requires_admin(settings, store, fake_manager, bot) -> None:
    dispatcher = build_cleanup_dispatcher(settings, store, fake_manager)
    await feed(dispatcher, bot, make_message_update("/cleanup", user_id=1002, chat_id=1002))
    assert "Admins only" in _last("sendMessage", bot).text


async def test_cleanup_preview_and_run(settings, store, fake_manager, bot) -> None:
    path = await add_completed(settings, store)
    dispatcher = build_cleanup_dispatcher(settings, store, fake_manager)
    await feed(dispatcher, bot, make_message_update("/cleanup"))
    preview = _last("sendMessage", bot)
    assert "1 completed file" in preview.text
    run = next(button for button in _buttons(preview.reply_markup) if button.text == "Run cleanup")
    await feed(dispatcher, bot, make_callback_update(run.callback_data))
    result = _last("editMessageText", bot)
    assert "Cleanup complete" in result.text
    assert not Path(path).exists()
    assert "Cleanup complete" in _answers(bot)[-1].text


async def test_cleanup_cancel_keeps_file(settings, store, fake_manager, bot) -> None:
    path = await add_completed(settings, store, job_id="cleanupjob02", name="keep.bin")
    dispatcher = build_cleanup_dispatcher(settings, store, fake_manager)
    await feed(dispatcher, bot, make_message_update("/cleanup"))
    preview = _last("sendMessage", bot)
    cancel = next(button for button in _buttons(preview.reply_markup) if button.text == "Cancel")
    await feed(dispatcher, bot, make_callback_update(cancel.callback_data))
    assert "Nothing was deleted" in _last("editMessageText", bot).text
    assert Path(path).exists()


async def test_cleanup_callback_rechecks_admin(settings, store, fake_manager, bot) -> None:
    await add_completed(settings, store)
    dispatcher = build_cleanup_dispatcher(settings, store, fake_manager)
    await feed(dispatcher, bot, make_callback_update("cln:run", user_id=1002, chat_id=1002))
    assert _answers(bot)[-1].text == "Admins only."
    assert _answers(bot)[-1].show_alert is True
