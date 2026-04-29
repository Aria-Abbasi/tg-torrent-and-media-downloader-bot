"""Queue pagination, ownership, status, and cancel behavior via real updates."""

from __future__ import annotations

from conftest import feed, make_callback_update, make_message_update

from bot.keyboards import JobCB, PageCB
from db.models import DownloadRecord

ACTIVE = ("queued", "active", "paused")


async def add_job(store, job_id: str, *, user_id: int = 1001, state: str = "active", title="Job"):
    await store.downloads.create(
        DownloadRecord(
            id=job_id,
            user_id=user_id,
            chat_id=user_id,
            source_url="https://example.com/file.zip",
            kind="http_file",
            engine="aria2" if state != "completed" else "aria2",
            title=title,
            state=state,
            total_bytes=1000,
            completed_bytes=500,
            speed_bps=10,
        )
    )


def _last(method_name: str, bot):
    matches = [r for r in bot.session_recorder.requests if r.__api_method__ == method_name]
    assert matches
    return matches[-1]


def _buttons(markup):
    return [button for row in markup.inline_keyboard for button in row]


def _answer_texts(bot) -> list[str]:
    return [
        request.text
        for request in bot.session_recorder.requests
        if request.__api_method__ == "answerCallbackQuery"
    ]


async def test_queue_pagination_and_safe_bounds(dispatcher, bot, store) -> None:
    for index in range(7):
        await add_job(store, f"queuejob{index:04d}", title=f"Job {index}")
    await feed(dispatcher, bot, make_message_update("/queue"))
    first = _last("sendMessage", bot)
    assert "Active queue" in first.text
    assert "page 1, 7 jobs" in first.text
    next_button = next(button for button in _buttons(first.reply_markup) if button.text == "Next")
    assert PageCB.unpack(next_button.callback_data).page == 1

    await feed(dispatcher, bot, make_callback_update(next_button.callback_data))
    second = _last("editMessageText", bot)
    assert "page 2, 7 jobs" in second.text
    assert "Job 0" in second.text
    prev_button = next(button for button in _buttons(second.reply_markup) if button.text == "Previous")
    assert PageCB.unpack(prev_button.callback_data).page == 0

    # Out-of-range pagination is clamped rather than looping or exposing blanks.
    await feed(dispatcher, bot, make_callback_update(PageCB(section="queue", page=99).pack()))
    clamped = _last("editMessageText", bot)
    assert "page 2, 7 jobs" in clamped.text

    # Commands accept the same human-facing, one-based page number.
    await feed(dispatcher, bot, make_message_update("/queue 2", update_id=12))
    assert "page 2, 7 jobs" in _last("sendMessage", bot).text


async def test_queue_hides_other_users(dispatcher, bot, store) -> None:
    await add_job(store, "mine00000001", user_id=1001, title="Mine")
    await add_job(store, "theirs000001", user_id=1002, title="Theirs")
    await feed(dispatcher, bot, make_message_update("/queue", user_id=1001))
    text = _last("sendMessage", bot).text
    assert "Mine" in text
    assert "Theirs" not in text


async def test_status_exact_prefix_and_ownership(dispatcher, bot, store) -> None:
    await add_job(store, "statusjob001", title="Status job")
    await feed(dispatcher, bot, make_message_update("/status statusjob001"))
    detail = _last("sendMessage", bot)
    assert "statusjob001" in detail.text
    assert "HTTP file" in detail.text
    assert "50.0%" in detail.text

    await feed(dispatcher, bot, make_message_update("/status status", update_id=8))
    assert "statusjob001" in _last("sendMessage", bot).text

    await feed(dispatcher, bot, make_message_update("/status statusjob001", user_id=1002))
    denied = _last("sendMessage", bot)
    assert "No download" in denied.text


async def test_cancel_command_and_button(dispatcher, bot, store, fake_manager) -> None:
    await add_job(store, "canceljob001", title="Cancel me")
    await feed(dispatcher, bot, make_message_update("/cancel canceljob001"))
    assert fake_manager.cancel_calls == [("canceljob001", 1001)]
    assert "Cancelled" in _last("sendMessage", bot).text
    record = await store.downloads.get("canceljob001")
    assert record.state == "cancelled"

    await add_job(store, "canceljob002", title="Another")
    await feed(dispatcher, bot, make_message_update("/cancel", update_id=9))
    listing = _last("sendMessage", bot)
    assert "Cancel a download" in listing.text
    button = next(button for button in _buttons(listing.reply_markup) if button.text.startswith("Cancel "))
    await feed(dispatcher, bot, make_callback_update(button.callback_data))
    assert fake_manager.cancel_calls[-1] == ("canceljob002", 1001)
    assert "Cancelled" in _last("editMessageText", bot).text


async def test_pause_resume_and_failure_alert(dispatcher, bot, store, fake_manager) -> None:
    await add_job(store, "pausejob0001", title="Pause me")
    await feed(
        dispatcher,
        bot,
        make_callback_update(JobCB(action="pause", job="pausejob0001").pack()),
    )
    assert fake_manager.pause_calls == [("pausejob0001", 1001)]
    assert "Paused" in _last("editMessageText", bot).text
    assert "Paused" in _answer_texts(bot)[-1]

    fake_manager.fail_pause = "Media downloads cannot be paused"
    await add_job(store, "pausejob0002", title="Cannot pause")
    await feed(
        dispatcher,
        bot,
        make_callback_update(JobCB(action="pause", job="pausejob0002").pack()),
    )
    assert _answer_texts(bot)[-1] == "Media downloads cannot be paused"

    await feed(
        dispatcher,
        bot,
        make_callback_update(JobCB(action="resume", job="pausejob0001").pack()),
    )
    assert "Downloading" in _last("editMessageText", bot).text
    assert "pausejob0001" in fake_manager.monitor_calls


def test_paused_media_has_no_resume_button() -> None:
    from conftest import make_record

    from bot.keyboards import status_keyboard

    markup = status_keyboard(make_record(state="paused", engine="ytdlp"))
    labels = [button.text for row in markup.inline_keyboard for button in row]
    assert "Resume" not in labels
    assert "Cancel" in labels


async def test_history_and_disk_commands(dispatcher, bot, store) -> None:
    await add_job(store, "historyjob01", state="completed", title="Finished job")
    await feed(dispatcher, bot, make_message_update("/history"))
    history = _last("sendMessage", bot)
    assert "History" in history.text
    assert "Finished job" in history.text

    await feed(dispatcher, bot, make_message_update("/disk"))
    disk = _last("sendMessage", bot)
    assert "Free:" in disk.text
    assert "New jobs blocked below" in disk.text


async def test_non_owner_cannot_cancel(dispatcher, bot, store, fake_manager) -> None:
    await add_job(store, "ownedjob0001", user_id=1001, title="Mine")
    await feed(
        dispatcher,
        bot,
        make_message_update("/cancel ownedjob0001", user_id=1002, chat_id=1002),
    )
    assert "No download" in _last("sendMessage", bot).text
    assert (await store.downloads.get("ownedjob0001")).state == "active"

    await feed(
        dispatcher,
        bot,
        make_callback_update(
            JobCB(action="cancel", job="ownedjob0001").pack(), user_id=1002, chat_id=1002
        ),
    )
    assert "No download" in _answer_texts(bot)[-1]
    assert (await store.downloads.get("ownedjob0001")).state == "active"


async def test_status_missing_argument_usage(dispatcher, bot) -> None:
    await feed(dispatcher, bot, make_message_update("/status"))
    assert "Usage: /status" in _last("sendMessage", bot).text
