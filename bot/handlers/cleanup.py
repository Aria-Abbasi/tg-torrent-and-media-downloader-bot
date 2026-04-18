"""Admin-only disk cleanup command and confirmation callbacks."""

from __future__ import annotations

import logging

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message

from bot import keyboards, views
from bot.commands import build_cleanup, edit_callback_message
from bot.keyboards import CleanupCB
from config import Settings
from db.store import Database
from engine.disk import DiskGuard
from scheduler.jobs import cleanup_completed_files

logger = logging.getLogger(__name__)


async def cleanup_command(
    message: Message,
    store: Database,
    disk: DiskGuard,
    settings: Settings,
    is_admin: bool,
) -> None:
    if not is_admin:
        await message.answer("Admins only.", reply_markup=keyboards.back_to_menu())
        return
    text, keyboard, _count = await build_cleanup(store, disk, settings)
    await message.answer(text, reply_markup=keyboard)


async def cleanup_callback(
    callback: CallbackQuery,
    callback_data: CleanupCB,
    store: Database,
    disk: DiskGuard,
    settings: Settings,
    is_admin: bool,
) -> None:
    if not is_admin:
        await callback.answer("Admins only.", show_alert=True)
        return
    if callback_data.action == "cancel":
        await edit_callback_message(
            callback, "Cleanup cancelled. Nothing was deleted.", keyboards.back_to_menu()
        )
        await callback.answer()
        return
    try:
        result = await cleanup_completed_files(
            store, disk, ttl_hours=settings.cleanup_ttl_hours
        )
    except Exception as exc:
        logger.exception("cleanup failed")
        await callback.answer("Cleanup failed; check the server logs.", show_alert=True)
        await edit_callback_message(
            callback,
            f"Cleanup failed: {views.escape_text(str(exc))}",
            keyboards.back_to_menu(),
        )
        return
    await edit_callback_message(
        callback,
        views.render_cleanup_result(
            len(result.removed), result.bytes_freed, len(result.skipped)
        ),
        keyboards.back_to_menu(),
    )
    await callback.answer("Cleanup complete")


def create_router() -> Router:
    router = Router(name="cleanup")
    router.message.register(cleanup_command, Command("cleanup"))
    router.callback_query.register(cleanup_callback, CleanupCB.filter())
    return router
