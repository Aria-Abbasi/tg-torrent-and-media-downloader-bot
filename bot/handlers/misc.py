"""Fallbacks for stale buttons and unrecognized text."""

from __future__ import annotations

from aiogram import F, Router
from aiogram.types import CallbackQuery, Message

from bot import keyboards


async def stale_callback(callback: CallbackQuery) -> None:
    await callback.answer(
        "This button is no longer valid. Use /help to start again.", show_alert=True
    )


async def unknown_text(message: Message, is_admin: bool) -> None:
    await message.answer(
        "I did not recognize that. Paste a link or use /help.",
        reply_markup=keyboards.main_menu(is_admin=is_admin),
    )


def create_router() -> Router:
    router = Router(name="misc")
    router.callback_query.register(stale_callback, F.data)
    router.message.register(unknown_text, F.text)
    return router
