"""View builders and safe callback-message helpers shared by handlers."""

from __future__ import annotations

import logging
from datetime import timedelta
from pathlib import Path

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardMarkup, Message

from bot import keyboards, views
from bot.views import PAGE_SIZE
from config import Settings
from db.models import DownloadRecord, DownloadState, utcnow
from db.store import Database
from engine.disk import DiskError, DiskGuard
from engine.progress import is_message_not_modified

logger = logging.getLogger(__name__)

_ACTIVE_STATES = (DownloadState.QUEUED, DownloadState.ACTIVE, DownloadState.PAUSED)
_TERMINAL_STATES = (DownloadState.COMPLETED, DownloadState.FAILED, DownloadState.CANCELLED)


def parse_page(raw: str | None, default: int = 0) -> int:
    if not raw:
        return default
    try:
        return max(0, int(raw.strip()))
    except (TypeError, ValueError):
        return default


async def build_queue(
    store: Database, user_id: int, page: int
) -> tuple[str, InlineKeyboardMarkup]:
    total = await store.downloads.count_for_user(user_id, states=_ACTIVE_STATES)
    last_page = max(0, (total - 1) // PAGE_SIZE) if total else 0
    page = min(max(0, page), last_page)
    records = await store.downloads.list_for_user(
        user_id, states=_ACTIVE_STATES, limit=PAGE_SIZE, offset=page * PAGE_SIZE
    )
    has_next = (page + 1) * PAGE_SIZE < total
    return (
        views.render_queue(records, page, total),
        keyboards.page_keyboard("queue", records, page, has_next),
    )


async def build_history(
    store: Database, user_id: int, page: int
) -> tuple[str, InlineKeyboardMarkup]:
    total = await store.downloads.count_for_user(user_id, states=_TERMINAL_STATES)
    last_page = max(0, (total - 1) // PAGE_SIZE) if total else 0
    page = min(max(0, page), last_page)
    records = await store.downloads.list_for_user(
        user_id, states=_TERMINAL_STATES, limit=PAGE_SIZE, offset=page * PAGE_SIZE
    )
    has_next = (page + 1) * PAGE_SIZE < total
    return (
        views.render_history(records, page, total),
        keyboards.page_keyboard("history", records, page, has_next),
    )


async def build_status(
    store: Database, user_id: int, job_id: str
) -> tuple[str, InlineKeyboardMarkup, DownloadRecord] | None:
    record = await store.downloads.get_for_user(job_id, user_id)
    if record is None and len(job_id) >= 4:
        candidates = await store.downloads.list_for_user(user_id, limit=50)
        matches = [item for item in candidates if item.id.startswith(job_id)]
        if len(matches) == 1:
            record = matches[0]
    if record is None:
        return None
    return views.render_status(record), keyboards.status_keyboard(record), record


async def build_disk(
    store: Database, disk: DiskGuard, settings: Settings, user_id: int
) -> str:
    try:
        usage = disk.snapshot()
    except DiskError as exc:
        return f"<b>Disk</b>\nCould not read disk usage: {views.escape_text(str(exc))}"
    active = await store.downloads.count_for_user(user_id, states=_ACTIVE_STATES)
    return views.render_disk(usage, disk, active_jobs=active)


async def build_cleanup(
    store: Database,
    disk: DiskGuard,
    settings: Settings,
    *,
    now=None,
) -> tuple[str, InlineKeyboardMarkup, int]:
    moment = now or utcnow()
    cutoff = moment - timedelta(hours=settings.cleanup_ttl_hours)
    records = await store.downloads.list_completed_before(cutoff)
    total_bytes = 0
    count = 0
    for record in records:
        if not record.file_path:
            continue
        try:
            total_bytes += Path(record.file_path).stat().st_size
        except OSError:
            continue
        count += 1
    text = views.render_cleanup_preview(
        count=count,
        total_bytes=total_bytes,
        ttl_hours=settings.cleanup_ttl_hours,
        target_free=disk.min_free_bytes,
    )
    keyboard = keyboards.cleanup_confirmation() if count else keyboards.back_to_menu()
    return text, keyboard, count


async def edit_callback_message(
    callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup
) -> Message | None:
    """Edit the callback's message, falling back to a fresh message."""

    message = callback.message
    if isinstance(message, Message):
        try:
            return await message.edit_text(
                text, reply_markup=keyboard, disable_web_page_preview=True
            )
        except TelegramBadRequest as exc:
            if is_message_not_modified(str(exc)):
                return message
            logger.warning("could not edit callback message: %s", exc)
    chat_id = message.chat.id if isinstance(message, Message) else callback.from_user.id
    try:
        return await callback.bot.send_message(
            chat_id, text, reply_markup=keyboard, disable_web_page_preview=True
        )
    except Exception:
        logger.warning("could not send callback fallback message", exc_info=True)
        return None
