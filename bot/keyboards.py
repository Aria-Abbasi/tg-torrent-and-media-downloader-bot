"""Inline keyboards and compact callback-data definitions."""

from __future__ import annotations

from typing import Literal

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.utils.keyboard import InlineKeyboardBuilder

from db.models import DownloadRecord


class MenuCB(CallbackData, prefix="menu"):
    action: Literal["menu", "download", "queue", "disk", "history", "help", "cleanup"]


class FormatCB(CallbackData, prefix="fmt"):
    pending: str
    key: Literal["1080p", "720p", "audio"]


class ConfirmCB(CallbackData, prefix="cfm"):
    pending: str
    action: Literal["go", "cancel"]


class CancelFlowCB(CallbackData, prefix="cnl"):
    pending: str


class JobCB(CallbackData, prefix="job"):
    action: Literal["pause", "resume", "cancel", "status"]
    job: str


class PageCB(CallbackData, prefix="page"):
    section: Literal["queue", "history"]
    page: int


class CleanupCB(CallbackData, prefix="cln"):
    action: Literal["run", "cancel"]


def _menu_button() -> InlineKeyboardButton:
    return InlineKeyboardButton(text="Menu", callback_data=MenuCB(action="menu").pack())


def _cancel_flow(pending: str) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text="Cancel", callback_data=CancelFlowCB(pending=pending).pack()
    )


def main_menu(*, is_admin: bool = False) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text="New download", callback_data=MenuCB(action="download").pack()),
        InlineKeyboardButton(text="Queue", callback_data=MenuCB(action="queue").pack()),
    )
    builder.row(
        InlineKeyboardButton(text="Disk", callback_data=MenuCB(action="disk").pack()),
        InlineKeyboardButton(text="History", callback_data=MenuCB(action="history").pack()),
    )
    builder.row(
        InlineKeyboardButton(text="Help", callback_data=MenuCB(action="help").pack()),
    )
    if is_admin:
        builder.row(
            InlineKeyboardButton(
                text="Cleanup (admin)", callback_data=MenuCB(action="cleanup").pack()
            )
        )
    return builder.as_markup()


def awaiting_url_keyboard() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_cancel_flow("url"), _menu_button())
    return builder.as_markup()


def format_picker(pending: str, choices: list[tuple[str, str]]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for key, label in choices:
        builder.row(
            InlineKeyboardButton(
                text=label, callback_data=FormatCB(pending=pending, key=key).pack()
            )
        )
    builder.row(_cancel_flow(pending))
    return builder.as_markup()


def confirmation(pending: str) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="Start download", callback_data=ConfirmCB(pending=pending, action="go").pack()
        ),
        InlineKeyboardButton(
            text="Cancel", callback_data=ConfirmCB(pending=pending, action="cancel").pack()
        ),
    )
    return builder.as_markup()


def progress_controls(record: DownloadRecord) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    buttons: list[InlineKeyboardButton] = []
    if record.state in {"queued", "active"} and record.engine == "aria2":
        buttons.append(
            InlineKeyboardButton(
                text="Pause",
                callback_data=JobCB(action="pause", job=record.id).pack(),
            )
        )
    if record.state == "paused" and record.engine == "aria2":
        buttons.append(
            InlineKeyboardButton(
                text="Resume",
                callback_data=JobCB(action="resume", job=record.id).pack(),
            )
        )
    if record.state in {"queued", "active", "paused"}:
        buttons.append(
            InlineKeyboardButton(
                text="Cancel",
                callback_data=JobCB(action="cancel", job=record.id).pack(),
            )
        )
    if buttons:
        builder.row(*buttons)
    builder.row(
        InlineKeyboardButton(
            text="Details", callback_data=JobCB(action="status", job=record.id).pack()
        ),
        _menu_button(),
    )
    return builder.as_markup()


def final_keyboard(record: DownloadRecord, link_url: str | None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if link_url:
        builder.row(InlineKeyboardButton(text="Open download", url=link_url))
    builder.row(
        InlineKeyboardButton(
            text="Details", callback_data=JobCB(action="status", job=record.id).pack()
        ),
        InlineKeyboardButton(
            text="New download", callback_data=MenuCB(action="download").pack()
        ),
    )
    builder.row(_menu_button())
    return builder.as_markup()


def status_keyboard(record: DownloadRecord, link_url: str | None = None) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    if link_url:
        builder.row(InlineKeyboardButton(text="Open download", url=link_url))
    buttons: list[InlineKeyboardButton] = []
    if record.state in {"queued", "active"} and record.engine == "aria2":
        buttons.append(
            InlineKeyboardButton(
                text="Pause", callback_data=JobCB(action="pause", job=record.id).pack()
            )
        )
    if record.state == "paused" and record.engine == "aria2":
        buttons.append(
            InlineKeyboardButton(
                text="Resume", callback_data=JobCB(action="resume", job=record.id).pack()
            )
        )
    if record.state in {"queued", "active", "paused"}:
        buttons.append(
            InlineKeyboardButton(
                text="Cancel", callback_data=JobCB(action="cancel", job=record.id).pack()
            )
        )
    if buttons:
        builder.row(*buttons)
    builder.row(_menu_button())
    return builder.as_markup()


def page_keyboard(
    section: Literal["queue", "history"],
    records: list[DownloadRecord],
    page: int,
    has_next: bool,
) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for record in records:
        builder.row(
            InlineKeyboardButton(
                text=f"{record.short_id} · {record.state}",
                callback_data=JobCB(action="status", job=record.id).pack(),
            )
        )
    navigation: list[InlineKeyboardButton] = []
    if page > 0:
        navigation.append(
            InlineKeyboardButton(
                text="Previous",
                callback_data=PageCB(section=section, page=page - 1).pack(),
            )
        )
    if has_next:
        navigation.append(
            InlineKeyboardButton(
                text="Next",
                callback_data=PageCB(section=section, page=page + 1).pack(),
            )
        )
    navigation.append(
        InlineKeyboardButton(
            text="Refresh",
            callback_data=PageCB(section=section, page=page).pack(),
        )
    )
    builder.row(*navigation)
    builder.row(_menu_button())
    return builder.as_markup()


def active_cancel_keyboard(records: list[DownloadRecord]) -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    for record in records:
        builder.row(
            InlineKeyboardButton(
                text=f"Cancel {record.short_id} · {record.state}",
                callback_data=JobCB(action="cancel", job=record.id).pack(),
            )
        )
    builder.row(_menu_button())
    return builder.as_markup()


def cleanup_confirmation() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(
            text="Run cleanup", callback_data=CleanupCB(action="run").pack()
        ),
        InlineKeyboardButton(
            text="Cancel", callback_data=CleanupCB(action="cancel").pack()
        ),
    )
    return builder.as_markup()


def back_to_menu() -> InlineKeyboardMarkup:
    builder = InlineKeyboardBuilder()
    builder.row(_menu_button())
    return builder.as_markup()
