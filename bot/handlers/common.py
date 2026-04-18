"""Start, help, disk, and main-menu handlers."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot import keyboards, views
from bot.commands import (
    build_cleanup,
    build_disk,
    build_history,
    build_queue,
    edit_callback_message,
)
from bot.keyboards import MenuCB
from bot.states import DownloadStates
from config import Settings
from db.store import Database
from engine.disk import DiskGuard


async def start(message: Message, state: FSMContext, is_admin: bool) -> None:
    await state.clear()
    await message.answer(views.render_welcome(), reply_markup=keyboards.main_menu(is_admin=is_admin))


async def help_command(message: Message, is_admin: bool) -> None:
    await message.answer(
        views.render_help(is_admin=is_admin), reply_markup=keyboards.main_menu(is_admin=is_admin)
    )


async def disk_command(
    message: Message, store: Database, disk: DiskGuard, settings: Settings
) -> None:
    await message.answer(
        await build_disk(store, disk, settings, message.from_user.id),
        reply_markup=keyboards.back_to_menu(),
    )


async def menu_action(
    callback: CallbackQuery,
    callback_data: MenuCB,
    state: FSMContext,
    store: Database,
    disk: DiskGuard,
    settings: Settings,
    is_admin: bool,
) -> None:
    action = callback_data.action
    if action == "menu":
        await state.clear()
        await edit_callback_message(
            callback, views.render_welcome(), keyboards.main_menu(is_admin=is_admin)
        )
    elif action == "download":
        await state.clear()
        await state.set_state(DownloadStates.awaiting_url)
        await edit_callback_message(
            callback,
            "Send a direct HTTP(S) file, magnet link, .torrent URL, or media page.\n"
            "You can also use /download &lt;url&gt;.",
            keyboards.awaiting_url_keyboard(),
        )
    elif action == "queue":
        text, keyboard = await build_queue(store, callback.from_user.id, 0)
        await edit_callback_message(callback, text, keyboard)
    elif action == "history":
        text, keyboard = await build_history(store, callback.from_user.id, 0)
        await edit_callback_message(callback, text, keyboard)
    elif action == "disk":
        await edit_callback_message(
            callback,
            await build_disk(store, disk, settings, callback.from_user.id),
            keyboards.back_to_menu(),
        )
    elif action == "cleanup":
        if not is_admin:
            await callback.answer("Admins only.", show_alert=True)
            return
        text, keyboard, _count = await build_cleanup(store, disk, settings)
        await edit_callback_message(callback, text, keyboard)
    else:
        await edit_callback_message(
            callback,
            views.render_help(is_admin=is_admin),
            keyboards.main_menu(is_admin=is_admin),
        )
    await callback.answer()


def create_router() -> Router:
    router = Router(name="common")
    router.message.register(start, CommandStart())
    router.message.register(help_command, Command("help"))
    router.message.register(disk_command, Command("disk"))
    router.callback_query.register(menu_action, MenuCB.filter())
    return router
