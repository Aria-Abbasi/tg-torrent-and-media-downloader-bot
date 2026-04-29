"""Real Update/CallbackQuery dispatch through the download FSM."""

from __future__ import annotations

from conftest import feed, make_callback_update, make_message_update

from bot.keyboards import CancelFlowCB, ConfirmCB, FormatCB


def _last(method_name: str, bot):
    matches = [
        request
        for request in bot.session_recorder.requests
        if request.__api_method__ == method_name
    ]
    assert matches, f"no {method_name} request recorded"
    return matches[-1]


def _buttons(markup) -> list:
    return [button for row in markup.inline_keyboard for button in row]


def _callback_after(text: str, bot) -> str:
    message = _last("sendMessage", bot)
    for button in _buttons(message.reply_markup):
        if button.text == text or button.text.startswith(text + " · "):
            return button.callback_data
    raise AssertionError(f"button {text!r} not found")


async def test_download_command_shows_confirmation_and_starts(dispatcher, bot, fake_manager, store) -> None:
    await feed(dispatcher, bot, make_message_update("/download https://example.com/file.zip"))
    card = _last("sendMessage", bot)
    assert "Confirm download" in card.text
    assert "HTTP file" in card.text
    assert "Free disk" in card.text
    confirm_data = _callback_after("Start download", bot)
    parsed = ConfirmCB.unpack(confirm_data)
    assert parsed.action == "go"

    await feed(dispatcher, bot, make_callback_update(confirm_data))
    assert fake_manager.enqueued
    assert fake_manager.enqueued[0]["urls"] == ["https://example.com/file.zip"]
    assert fake_manager.monitor_calls
    edit = _last("editMessageText", bot)
    assert "Example" in edit.text or "file.zip" in edit.text
    assert store.downloads is not None
    record = await store.downloads.get(fake_manager.monitor_calls[0])
    assert record is not None
    assert record.message_id is not None

    # The card is consumed: a duplicate click is stale and queues nothing new.
    await feed(dispatcher, bot, make_callback_update(confirm_data))
    answers = [r for r in bot.session_recorder.requests if r.__api_method__ == "answerCallbackQuery"]
    assert "expired" in answers[-1].text.lower()
    assert len(fake_manager.enqueued) == 1


async def test_download_without_argument_prompts_and_can_cancel(dispatcher, bot, fake_manager) -> None:
    await feed(dispatcher, bot, make_message_update("/download"))
    prompt = _last("sendMessage", bot)
    assert "Send the link" in prompt.text
    cancel_data = _callback_after("Cancel", bot)
    await feed(dispatcher, bot, make_callback_update(cancel_data))
    assert not fake_manager.enqueued
    edit = _last("editMessageText", bot)
    assert "cancelled" in edit.text.lower()


async def test_media_format_picker_and_confirmation(dispatcher, bot, fake_manager) -> None:
    await feed(
        dispatcher,
        bot,
        make_message_update("/download https://www.youtube.com/watch?v=abc123"),
    )
    assert fake_manager.probed == ["https://www.youtube.com/watch?v=abc123"]
    picker = _last("sendMessage", bot)
    assert "Choose a format" in picker.text
    assert "Sample Video" in picker.text
    assert "1080p MP4" in picker.text
    format_data = _callback_after("720p MP4", bot)
    parsed = FormatCB.unpack(format_data)
    assert parsed.key == "720p"
    pending = parsed.pending

    await feed(dispatcher, bot, make_callback_update(format_data))
    confirmation = _last("editMessageText", bot)
    assert "Confirm download" in confirmation.text
    assert "Free disk" in confirmation.text

    go_data = ConfirmCB(pending=pending, action="go").pack()
    await feed(dispatcher, bot, make_callback_update(go_data))
    assert fake_manager.enqueued
    assert fake_manager.enqueued[-1]["choice"].key == "720p"
    assert fake_manager.monitor_calls


async def test_stale_format_callback_is_answered(dispatcher, bot) -> None:
    await feed(dispatcher, bot, make_callback_update(FormatCB(pending="deadbeef", key="720p").pack()))
    answers = [r for r in bot.session_recorder.requests if r.__api_method__ == "answerCallbackQuery"]
    assert "expired" in answers[-1].text.lower()
    assert answers[-1].show_alert is True


async def test_invalid_url_keeps_user_in_prompt(dispatcher, bot) -> None:
    await feed(dispatcher, bot, make_message_update("/download file:///etc/passwd"))
    message = _last("sendMessage", bot)
    assert "cannot be used" in message.text
    assert "Only http" in message.text
    # A retry with a valid direct URL still works from the awaiting state.
    await feed(dispatcher, bot, make_message_update("https://example.com/retry.zip", update_id=5))
    assert "Confirm download" in _last("sendMessage", bot).text


async def test_probe_failure_is_reported(dispatcher, bot, fake_manager) -> None:
    from engine.manager import DownloadRejected

    fake_manager.probe_error = DownloadRejected("unsupported page")
    await feed(dispatcher, bot, make_message_update("/download https://vimeo.com/12345"))
    message = _last("sendMessage", bot)
    assert "Could not inspect" in message.text
    assert "unsupported page" in message.text
    assert not fake_manager.enqueued


async def test_torrent_url_confirmation(dispatcher, bot, fake_manager) -> None:
    await feed(dispatcher, bot, make_message_update("/download https://example.com/linux.torrent"))
    card = _last("sendMessage", bot)
    assert "Torrent file" in card.text
    go_data = _callback_after("Start download", bot)
    await feed(dispatcher, bot, make_callback_update(go_data))
    assert fake_manager.enqueued
    assert fake_manager.enqueued[-1]["url"] == "https://example.com/linux.torrent"


async def test_magnet_confirmation_queues_magnet(dispatcher, bot, fake_manager) -> None:
    magnet = "magnet:?xt=urn:btih:" + "c" * 40 + "&dn=Example"
    await feed(dispatcher, bot, make_message_update(f"/download {magnet}"))
    card = _last("sendMessage", bot)
    assert "Magnet" in card.text
    go_data = _callback_after("Start download", bot)
    await feed(dispatcher, bot, make_callback_update(go_data))
    assert fake_manager.enqueued
    assert fake_manager.enqueued[-1]["kind"] == "magnet"
    assert fake_manager.enqueued[-1]["url"] == magnet


async def test_stale_url_cancel_does_not_clear_newer_flow(dispatcher, bot, fake_manager) -> None:
    await feed(
        dispatcher,
        bot,
        make_message_update("/download https://www.youtube.com/watch?v=abc123"),
    )
    assert fake_manager.probed
    await feed(
        dispatcher,
        bot,
        make_callback_update(CancelFlowCB(pending="url").pack()),
    )
    answers = [
        request
        for request in bot.session_recorder.requests
        if request.__api_method__ == "answerCallbackQuery"
    ]
    assert "expired" in answers[-1].text.lower()
    # The picker is still usable after the stale cancel is rejected.
    picker = _last("sendMessage", bot)
    assert "Choose a format" in picker.text
