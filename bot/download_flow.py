"""Paste, format selection, confirmation, and self-updating progress messages."""

from __future__ import annotations

import logging
import secrets
from pathlib import Path

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile, Message

from bot import keyboards, views
from bot.commands import edit_callback_message
from bot.keyboards import CancelFlowCB, ConfirmCB, FormatCB
from bot.states import DownloadStates
from config import Settings
from db.models import DownloadRecord
from db.store import Database
from engine.detect import SourceError, SourceKind, detect_source
from engine.disk import DiskError, DiskGuard
from engine.manager import DownloadError, DownloadManager, ProgressSink
from engine.progress import format_bytes, is_message_not_modified, safe_truncate
from engine.ytdlp_runner import FormatChoice, MediaMetadata, format_choices

logger = logging.getLogger(__name__)


MAX_URLS = 8


class TelegramProgressSink(ProgressSink):
    """Keeps one Telegram message up to date without failing the download."""

    def __init__(
        self,
        bot: Bot,
        chat_id: int,
        message_id: int,
        manager: DownloadManager,
        settings: Settings,
    ) -> None:
        self.bot = bot
        self.chat_id = chat_id
        self.message_id = message_id
        self.manager = manager
        self.settings = settings

    async def update(self, record: DownloadRecord, text: str) -> None:
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=text,
                reply_markup=keyboards.progress_controls(record),
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if is_message_not_modified(str(exc)):
                return
            logger.warning("progress edit failed id=%s: %s", record.id, exc)
        except TelegramAPIError as exc:
            logger.warning("progress edit failed id=%s: %s", record.id, exc)

    async def finished(self, record: DownloadRecord, link_url: str | None) -> None:
        text = self.manager.render_text(record)
        if record.state == "completed":
            if link_url:
                text += (
                    f"\n\nThe Open button is a signed link valid for "
                    f"{self.settings.link_ttl_hours}h and limited to "
                    f"{self.settings.link_max_uses} use(s)."
                )
            else:
                text += "\n\nThe file finished, but a download link could not be created."
        elif record.state == "failed":
            text += "\n\nNothing else will be downloaded for this job."
        elif record.state == "cancelled":
            text += "\n\nThe engine job was cancelled."
        keyboard = keyboards.final_keyboard(record, link_url)
        edited = False
        try:
            await self.bot.edit_message_text(
                chat_id=self.chat_id,
                message_id=self.message_id,
                text=safe_truncate(text),
                reply_markup=keyboard,
                disable_web_page_preview=True,
            )
            edited = True
        except TelegramBadRequest as exc:
            if is_message_not_modified(str(exc)):
                edited = True
            else:
                logger.warning("final edit failed id=%s: %s", record.id, exc)
        except TelegramAPIError as exc:
            logger.warning("final edit failed id=%s: %s", record.id, exc)
        if not edited:
            try:
                await self.bot.send_message(
                    self.chat_id,
                    safe_truncate(text),
                    reply_markup=keyboard,
                    disable_web_page_preview=True,
                )
            except TelegramAPIError:
                logger.warning("could not send final message id=%s", record.id, exc_info=True)
        if record.state == "completed" and record.file_path:
            await self._maybe_upload(record)

    async def _maybe_upload(self, record: DownloadRecord) -> None:
        path = Path(record.file_path or "")
        if not path.is_file():
            return
        try:
            size = path.stat().st_size
        except OSError:
            return
        if size > self.settings.upload_limit_bytes:
            return
        caption = safe_truncate(
            f"<b>{views.safe_title(record.title)}</b>\n{format_bytes(size)}", 1000
        )
        try:
            await self.bot.send_document(
                self.chat_id,
                FSInputFile(path),
                caption=caption,
                parse_mode="HTML",
            )
        except TelegramAPIError:
            logger.warning("document upload failed id=%s", record.id, exc_info=True)


class Pending:
    """Small helpers for the FSM payload stored between picker and confirmation."""

    @staticmethod
    def matches(data: dict, pending: str) -> bool:
        return bool(data) and data.get("pending") == pending


async def _send_prompt(message: Message, text: str) -> None:
    await message.answer(text, reply_markup=keyboards.awaiting_url_keyboard())


async def handle_sources(
    message: Message,
    urls: list[str],
    state: FSMContext,
    manager: DownloadManager,
    disk: DiskGuard,
    settings: Settings,
) -> None:
    """Classify one or more pasted targets and open the right next step."""

    cleaned = [url.strip() for url in urls if url.strip()]
    if not cleaned:
        await state.set_state(DownloadStates.awaiting_url)
        await _send_prompt(
            message,
            "Send a direct HTTP(S) file, magnet link, .torrent URL, or media page.\n"
            "Example: <code>https://example.com/archive.zip</code>",
        )
        return
    if len(cleaned) > MAX_URLS:
        await message.answer(f"At most {MAX_URLS} mirrors can be queued at once.")
        return
    try:
        sources = [
            detect_source(url, allow_private_targets=settings.allow_private_targets)
            for url in cleaned
        ]
    except SourceError as exc:
        await state.set_state(DownloadStates.awaiting_url)
        await _send_prompt(
            message, f"That link cannot be used: {views.escape_text(str(exc))}"
        )
        return

    kinds = {source.kind for source in sources}
    if len(kinds) != 1:
        await message.answer("Queue one type of source at a time; mixed links are not combined.")
        return
    kind = sources[0].kind
    if kind is not SourceKind.HTTP_FILE and len(sources) > 1:
        await message.answer("Only HTTP file mirrors can be queued together.")
        return

    pending_id = secrets.token_hex(6)
    if kind is SourceKind.MEDIA:
        try:
            metadata = await manager.probe(sources[0].url)
        except DownloadError as exc:
            await state.set_state(DownloadStates.awaiting_url)
            await _send_prompt(
                message,
                f"Could not inspect that media page: {views.escape_text(str(exc))}",
            )
            return
        choices = format_choices(metadata)
        available = [choice for choice in choices if choice.available]
        if not available:
            await message.answer("No downloadable format was found for that page.")
            return
        try:
            free = disk.snapshot().free
        except DiskError:
            free = None
        await state.set_data(
            {
                "pending": pending_id,
                "kind": kind.value,
                "urls": [source.url for source in sources],
                "title": metadata.title,
                "metadata": metadata.model_dump(),
                "choices": [choice.model_dump() for choice in choices],
            }
        )
        await state.set_state(DownloadStates.choosing_format)
        await message.answer(
            views.render_format_picker(metadata, choices, free_bytes=free),
            reply_markup=keyboards.format_picker(
                pending_id, [(choice.key, _choice_button_label(choice)) for choice in available]
            ),
        )
        return

    try:
        decision = disk.preflight(0)
    except DiskError as exc:
        await message.answer(f"Disk check failed: {exc}")
        return
    if not decision.allowed:
        await message.answer(f"Download blocked: {decision.short_reason}")
        return
    title = _title_for(sources[0], kind)
    await state.set_data(
        {
            "pending": pending_id,
            "kind": kind.value,
            "urls": [source.url for source in sources],
            "title": title,
        }
    )
    await state.set_state(DownloadStates.confirming)
    await message.answer(
        views.render_confirmation(
            title=title,
            kind=kind.value,
            destination=str(settings.download_dir),
            free_bytes=decision.usage.free,
            expected_bytes=0,
            mirror_count=len(sources),
        ),
        reply_markup=keyboards.confirmation(pending_id),
    )


def _choice_button_label(choice: FormatChoice) -> str:
    size = f" · {format_bytes(choice.filesize)}" if choice.filesize else ""
    return f"{choice.title}{size}"


def _title_for(source, kind: SourceKind) -> str:
    if kind is SourceKind.MAGNET:
        return "Magnet download"
    if kind is SourceKind.TORRENT:
        name = (source.filename or "torrent").removesuffix(".torrent")
        return name or "Torrent download"
    return source.filename or "HTTP download"


async def download_command(
    message: Message,
    command: CommandObject,
    state: FSMContext,
    manager: DownloadManager,
    disk: DiskGuard,
    settings: Settings,
) -> None:
    raw = (command.args or "").strip()
    if not raw:
        await state.set_state(DownloadStates.awaiting_url)
        await _send_prompt(
            message,
            "Send the link to download. HTTP files, magnets, .torrent URLs, and media "
            "pages are supported.\nYou can also paste a link directly in this chat.",
        )
        return
    await handle_sources(message, raw.split(), state, manager, disk, settings)


async def awaiting_url(
    message: Message,
    state: FSMContext,
    manager: DownloadManager,
    disk: DiskGuard,
    settings: Settings,
) -> None:
    text = (message.text or "").strip()
    if not text:
        await _send_prompt(message, "Send a URL as text, or press Cancel.")
        return
    await handle_sources(message, text.split(), state, manager, disk, settings)


async def pasted_url(
    message: Message,
    state: FSMContext,
    manager: DownloadManager,
    disk: DiskGuard,
    settings: Settings,
) -> None:
    await handle_sources(message, (message.text or "").split(), state, manager, disk, settings)


async def cancel_flow(
    callback: CallbackQuery, callback_data: CancelFlowCB, state: FSMContext
) -> None:
    data = await state.get_data()
    current_state = await state.get_state()
    if callback_data.pending == "url":
        if current_state != DownloadStates.awaiting_url.state:
            await callback.answer("That button has expired.", show_alert=True)
            return
    elif not Pending.matches(data, callback_data.pending):
        await callback.answer("That button has expired.", show_alert=True)
        return
    await state.clear()
    await edit_callback_message(
        callback,
        "Download cancelled. Nothing was queued.",
        keyboards.back_to_menu(),
    )
    await callback.answer()


async def choose_format(
    callback: CallbackQuery,
    callback_data: FormatCB,
    state: FSMContext,
    manager: DownloadManager,
    disk: DiskGuard,
    settings: Settings,
) -> None:
    data = await state.get_data()
    if (
        await state.get_state() != DownloadStates.choosing_format.state
        or not Pending.matches(data, callback_data.pending)
    ):
        await callback.answer(
            "That selection has expired. Send the media link again.", show_alert=True
        )
        return
    choices = [FormatChoice.model_validate(item) for item in data.get("choices", [])]
    selected = next(
        (choice for choice in choices if choice.key == callback_data.key and choice.available),
        None,
    )
    if selected is None:
        await callback.answer("That format is not available.", show_alert=True)
        return
    metadata = MediaMetadata.model_validate(data["metadata"])
    await state.update_data(choice=selected.model_dump())
    await state.set_state(DownloadStates.confirming)
    try:
        free = disk.snapshot().free
    except DiskError:
        free = 0
    await edit_callback_message(
        callback,
        views.render_confirmation(
            title=metadata.title,
            kind=SourceKind.MEDIA.value,
            destination=str(settings.download_dir),
            free_bytes=free,
            expected_bytes=selected.filesize,
        ),
        keyboards.confirmation(callback_data.pending),
    )
    await callback.answer("Format selected")


async def confirm_cancel(
    callback: CallbackQuery, callback_data: ConfirmCB, state: FSMContext
) -> None:
    data = await state.get_data()
    if not Pending.matches(data, callback_data.pending):
        await callback.answer("That card has expired.", show_alert=True)
        return
    await state.clear()
    await edit_callback_message(
        callback, "Download cancelled. Nothing was queued.", keyboards.back_to_menu()
    )
    await callback.answer()


async def confirm_start(
    callback: CallbackQuery,
    callback_data: ConfirmCB,
    state: FSMContext,
    manager: DownloadManager,
    store: Database,
    settings: Settings,
) -> None:
    data = await state.get_data()
    if (
        await state.get_state() != DownloadStates.confirming.state
        or not Pending.matches(data, callback_data.pending)
    ):
        await callback.answer("That card has expired. Send the link again.", show_alert=True)
        return
    kind = data.get("kind")
    urls: list[str] = list(data.get("urls") or [])
    title = data.get("title")
    await state.clear()
    try:
        if kind == SourceKind.MEDIA.value:
            metadata = MediaMetadata.model_validate(data["metadata"])
            choice = FormatChoice.model_validate(data["choice"])
            record = await manager.enqueue_media(
                user_id=callback.from_user.id,
                chat_id=_callback_chat_id(callback),
                metadata=metadata,
                choice=choice,
            )
        elif kind == SourceKind.MAGNET.value:
            record = await manager.enqueue_magnet(
                user_id=callback.from_user.id,
                chat_id=_callback_chat_id(callback),
                url=urls[0],
                title=title,
            )
        elif kind == SourceKind.TORRENT.value:
            record = await manager.enqueue_torrent(
                user_id=callback.from_user.id,
                chat_id=_callback_chat_id(callback),
                url=urls[0],
                title=title,
            )
        else:
            record = await manager.enqueue_http(
                user_id=callback.from_user.id,
                chat_id=_callback_chat_id(callback),
                urls=urls,
                title=title,
            )
    except DownloadError as exc:
        await edit_callback_message(
            callback,
            f"<b>Download not started</b>\n{views.escape_text(str(exc))}",
            keyboards.back_to_menu(),
        )
        await callback.answer("Could not start the download.", show_alert=True)
        return

    text = manager.render_text(record)
    message = await edit_callback_message(
        callback, text, keyboards.progress_controls(record)
    )
    message_id = message.message_id if message is not None else 0
    if message is not None:
        await store.downloads.set_message_id(record.id, message.message_id)
    sink = TelegramProgressSink(
        callback.bot,
        _callback_chat_id(callback),
        message_id,
        manager,
        settings,
    )
    manager.start_monitor(record.id, sink)
    await callback.answer("Download started")


def _callback_chat_id(callback: CallbackQuery) -> int:
    if isinstance(callback.message, Message):
        return callback.message.chat.id
    return callback.from_user.id


def create_router() -> Router:
    router = Router(name="download")
    router.message.register(download_command, Command("download"))
    router.message.register(awaiting_url, DownloadStates.awaiting_url)
    router.message.register(pasted_url, F.text.regexp(r"(?i)^(?:https?://|magnet:)"))
    router.callback_query.register(cancel_flow, CancelFlowCB.filter())
    router.callback_query.register(choose_format, FormatCB.filter())
    router.callback_query.register(confirm_cancel, ConfirmCB.filter(F.action == "cancel"))
    router.callback_query.register(confirm_start, ConfirmCB.filter(F.action == "go"))
    return router
