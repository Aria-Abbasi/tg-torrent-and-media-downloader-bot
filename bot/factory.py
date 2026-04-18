"""Bot and dispatcher construction with injected services."""

from __future__ import annotations

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage

from bot import download_flow
from bot.handlers import cleanup, common, jobs, misc
from bot.middlewares import AuthMiddleware, global_error_handler
from config import ConfigError, Settings
from db.store import Database
from engine.disk import DiskGuard
from engine.manager import DownloadManager


def create_bot(settings: Settings) -> Bot:
    if not settings.bot_token:
        raise ConfigError("BOT_TOKEN is required to start the bot")
    return Bot(
        token=settings.bot_token,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )


def build_dispatcher(
    settings: Settings,
    store: Database,
    manager: DownloadManager,
    disk: DiskGuard,
    *,
    storage: MemoryStorage | None = None,
) -> Dispatcher:
    """Wire routers, middleware, workflow data, and error handling."""

    dispatcher = Dispatcher(storage=storage or MemoryStorage())
    dispatcher["settings"] = settings
    dispatcher["store"] = store
    dispatcher["manager"] = manager
    dispatcher["disk"] = disk

    auth = AuthMiddleware(settings.allowed_ids, settings.admin_ids)
    dispatcher.message.outer_middleware(auth)
    dispatcher.callback_query.outer_middleware(auth)

    dispatcher.include_router(common.create_router())
    dispatcher.include_router(download_flow.create_router())
    dispatcher.include_router(jobs.create_router())
    dispatcher.include_router(cleanup.create_router())
    dispatcher.include_router(misc.create_router())

    dispatcher.errors.register(global_error_handler)
    return dispatcher
