"""The Telegram progress sink: edits, no-op handling, fallback, uploads."""

from __future__ import annotations

from types import SimpleNamespace

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText
from conftest import make_record

from bot.download_flow import TelegramProgressSink


def _bad_request(message: str) -> TelegramBadRequest:
    return TelegramBadRequest(
        method=EditMessageText(chat_id=1001, message_id=55, text="x"), message=message
    )


async def test_finished_sends_document_and_open_button(settings, bot, fake_manager, tmp_path) -> None:
    path = tmp_path / "small.bin"
    path.write_bytes(b"tiny")
    record = make_record(state="completed", file_path=str(path))
    sink = TelegramProgressSink(bot, 1001, 55, fake_manager, settings)
    await sink.finished(record, "http://testserver/d/abc")
    methods = [request.__api_method__ for request in bot.session_recorder.requests]
    assert "editMessageText" in methods
    assert "sendDocument" in methods
    edit = next(r for r in bot.session_recorder.requests if r.__api_method__ == "editMessageText")
    url_buttons = [
        button
        for row in edit.reply_markup.inline_keyboard
        for button in row
        if button.url == "http://testserver/d/abc"
    ]
    assert url_buttons
    document = next(r for r in bot.session_recorder.requests if r.__api_method__ == "sendDocument")
    assert document.caption
    assert "small.bin" in document.caption or "Example" in document.caption


async def test_update_ignores_not_modified(settings, fake_manager) -> None:
    calls: list[str] = []

    async def edit_message_text(**kwargs):
        calls.append("edit")
        raise _bad_request("Bad Request: message is not modified")

    bot = SimpleNamespace(edit_message_text=edit_message_text, send_message=edit_message_text)
    sink = TelegramProgressSink(bot, 1001, 55, fake_manager, settings)
    await sink.update(make_record(), "text")
    assert calls == ["edit"]


async def test_finished_falls_back_when_edit_fails(settings, fake_manager) -> None:
    calls: list[str] = []

    async def edit_message_text(**kwargs):
        calls.append("edit")
        raise _bad_request("Bad Request: message to edit not found")

    async def send_message(*args, **kwargs):
        calls.append("send")

    bot = SimpleNamespace(edit_message_text=edit_message_text, send_message=send_message)
    sink = TelegramProgressSink(bot, 1001, 55, fake_manager, settings)
    await sink.finished(make_record(state="failed", error="boom"), None)
    assert calls == ["edit", "send"]
