"""Authentication middleware and the global error handler."""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from aiogram import BaseMiddleware
from aiogram.exceptions import TelegramAPIError
from aiogram.types import CallbackQuery, ErrorEvent, Message, TelegramObject

logger = logging.getLogger(__name__)

Handler = Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]]


class AuthMiddleware(BaseMiddleware):
    """Deny every update from a Telegram id outside the allowlist."""

    def __init__(self, allowed_ids: frozenset[int], admin_ids: frozenset[int]) -> None:
        self.allowed_ids = allowed_ids
        self.admin_ids = admin_ids

    async def __call__(
        self,
        handler: Handler,
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None:
            logger.warning("ignoring update without a Telegram user")
            return None
        if user.id not in self.allowed_ids:
            logger.warning("denied unauthorized telegram user id=%s", user.id)
            await self._deny(event, user.id)
            return None
        data["is_admin"] = user.id in self.admin_ids
        data["authorized_user_id"] = user.id
        return await handler(event, data)

    async def _deny(self, event: TelegramObject, user_id: int) -> None:
        text = (
            "Access denied. This is a private download console.\n"
            f"Your Telegram ID is <code>{user_id}</code>; ask the operator to add it "
            "to ALLOWED_USER_IDS."
        )
        try:
            if isinstance(event, Message):
                await event.answer(text)
            elif isinstance(event, CallbackQuery):
                await event.answer("Access denied.", show_alert=True)
        except TelegramAPIError:
            logger.warning("could not deliver access-denied message", exc_info=True)


async def global_error_handler(event: ErrorEvent) -> bool:
    """Log the failure and give the operator a neutral, safe response."""

    exception = event.exception
    logger.error(
        "unhandled update error",
        exc_info=(type(exception), exception, exception.__traceback__),
    )
    update = event.update
    try:
        if update.callback_query is not None:
            await update.callback_query.answer(
                "Something went wrong. Please try again or use /help.", show_alert=True
            )
        elif update.message is not None:
            await update.message.answer(
                "Something went wrong. Please try again or use /help."
            )
    except TelegramAPIError:
        logger.warning("could not deliver the error notice", exc_info=True)
    return True
