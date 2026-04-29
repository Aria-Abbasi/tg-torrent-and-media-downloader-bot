"""Allowlist middleware and admin flag injection."""

from __future__ import annotations

from conftest import feed, make_callback_update, make_message_update


def _texts(bot) -> list[str]:
    return bot.session_recorder.sent_texts()


async def test_allowed_user_reaches_start(dispatcher, bot) -> None:
    await feed(dispatcher, bot, make_message_update("/start"))
    texts = _texts(bot)
    assert any("Download console" in text for text in texts)
    send = bot.session_recorder.requests[-1]
    assert send.__api_method__ == "sendMessage"
    assert send.reply_markup is not None


async def test_unauthorized_message_is_denied(dispatcher, bot) -> None:
    await feed(dispatcher, bot, make_message_update("/start", user_id=9999, chat_id=9999))
    texts = _texts(bot)
    assert texts
    assert "Access denied" in texts[-1]
    assert "9999" in texts[-1]
    assert all("Download console" not in text for text in texts)


async def test_unauthorized_callback_is_answered_with_alert(dispatcher, bot) -> None:
    await feed(dispatcher, bot, make_callback_update("menu:queue", user_id=9999))
    answers = [
        request
        for request in bot.session_recorder.requests
        if request.__api_method__ == "answerCallbackQuery"
    ]
    assert answers
    assert answers[-1].show_alert is True
    assert "Access denied" in answers[-1].text


async def test_admin_flag_controls_cleanup_menu(dispatcher, bot, fake_manager) -> None:
    await feed(dispatcher, bot, make_callback_update("menu:cleanup", user_id=1002, chat_id=1002))
    answers = [
        request
        for request in bot.session_recorder.requests
        if request.__api_method__ == "answerCallbackQuery"
    ]
    assert answers[-1].text == "Admins only."
    assert answers[-1].show_alert is True
