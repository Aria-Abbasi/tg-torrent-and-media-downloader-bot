"""Queue, status, history, pagination, and cancel handlers."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandObject
from aiogram.types import CallbackQuery, Message

from bot import keyboards, views
from bot.commands import (
    build_history,
    build_queue,
    build_status,
    edit_callback_message,
    parse_page,
)
from bot.download_flow import TelegramProgressSink
from bot.keyboards import JobCB, PageCB
from config import Settings
from db.models import DownloadState
from db.store import Database
from engine.manager import DownloadError, DownloadManager


def _command_page(raw: str | None) -> int:
    """Interpret /queue 2 as the second human-facing page."""

    if not raw or not raw.strip():
        return 0
    return max(0, parse_page(raw) - 1)


async def queue_command(
    message: Message, command: CommandObject, store: Database
) -> None:
    page = _command_page(command.args)
    text, keyboard = await build_queue(store, message.from_user.id, page)
    await message.answer(text, reply_markup=keyboard)


async def history_command(
    message: Message, command: CommandObject, store: Database
) -> None:
    page = _command_page(command.args)
    text, keyboard = await build_history(store, message.from_user.id, page)
    await message.answer(text, reply_markup=keyboard)


async def status_command(
    message: Message, command: CommandObject, store: Database
) -> None:
    job_id = (command.args or "").strip().split()[0] if (command.args or "").strip() else ""
    if not job_id:
        await message.answer(
            "Usage: /status &lt;id&gt;\nUse /queue to copy an id.",
            reply_markup=keyboards.back_to_menu(),
        )
        return
    built = await build_status(store, message.from_user.id, job_id)
    if built is None:
        await message.answer(
            "No download with that id belongs to you.",
            reply_markup=keyboards.back_to_menu(),
        )
        return
    text, keyboard, _record = built
    await message.answer(text, reply_markup=keyboard)


async def cancel_command(
    message: Message,
    command: CommandObject,
    store: Database,
    manager: DownloadManager,
) -> None:
    job_id = (command.args or "").strip().split()[0] if (command.args or "").strip() else ""
    if not job_id:
        records = await store.downloads.list_for_user(
            message.from_user.id,
            states=(DownloadState.QUEUED, DownloadState.ACTIVE, DownloadState.PAUSED),
            limit=10,
        )
        await message.answer(
            views.render_cancel_prompt(records),
            reply_markup=keyboards.active_cancel_keyboard(records),
        )
        return
    try:
        await manager.cancel(job_id, message.from_user.id)
    except DownloadError as exc:
        await message.answer(
            views.escape_text(str(exc)), reply_markup=keyboards.back_to_menu()
        )
        return
    built = await build_status(store, message.from_user.id, job_id)
    text = built[0] if built is not None else "Cancelled."
    await message.answer(text, reply_markup=keyboards.back_to_menu())


async def paginate(
    callback: CallbackQuery, callback_data: PageCB, store: Database
) -> None:
    if callback_data.section == "queue":
        text, keyboard = await build_queue(store, callback.from_user.id, callback_data.page)
    else:
        text, keyboard = await build_history(store, callback.from_user.id, callback_data.page)
    await edit_callback_message(callback, text, keyboard)
    await callback.answer()


async def job_action(
    callback: CallbackQuery,
    callback_data: JobCB,
    manager: DownloadManager,
    store: Database,
    settings: Settings,
) -> None:
    record = None
    try:
        if callback_data.action == "pause":
            record = await manager.pause(callback_data.job, callback.from_user.id)
        elif callback_data.action == "resume":
            record = await manager.resume(callback_data.job, callback.from_user.id)
            if isinstance(callback.message, Message):
                sink = TelegramProgressSink(
                    callback.bot,
                    callback.message.chat.id,
                    callback.message.message_id,
                    manager,
                    settings,
                )
                manager.start_monitor(record.id, sink)
        elif callback_data.action == "cancel":
            record = await manager.cancel(callback_data.job, callback.from_user.id)
        elif callback_data.action == "status":
            record = await manager.get(callback_data.job, callback.from_user.id)
    except DownloadError as exc:
        await callback.answer(str(exc), show_alert=True)
        return

    if record is None:
        await callback.answer("That download no longer exists.", show_alert=True)
        return
    text = views.render_status(record)
    keyboard = keyboards.status_keyboard(record)
    await edit_callback_message(callback, text, keyboard)
    labels = {
        "pause": "Paused",
        "resume": "Resumed",
        "cancel": "Cancelled",
        "status": "",
    }
    await callback.answer(labels.get(callback_data.action, ""))



def create_router() -> Router:
    router = Router(name="jobs")
    router.message.register(queue_command, Command("queue"))
    router.message.register(history_command, Command("history"))
    router.message.register(status_command, Command("status"))
    router.message.register(cancel_command, Command("cancel"))
    router.callback_query.register(paginate, PageCB.filter())
    router.callback_query.register(job_action, JobCB.filter())
    return router
