"""Application entrypoint: bot polling, FastAPI companion, scheduler, shutdown."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys
import threading

import httpx
import uvicorn

from bot.factory import build_dispatcher, create_bot
from config import ConfigError, Settings, validate_runtime
from db.store import Database
from engine.aria2_rpc import Aria2Client
from engine.disk import DiskGuard
from engine.manager import DownloadManager
from engine.ytdlp_runner import YtDlpRunner
from logging_setup import configure_logging
from scheduler.jobs import build_scheduler
from web.app import create_app
from web.temp_links import SignedLinkService

logger = logging.getLogger(__name__)


class _QuietUvicornServer(uvicorn.Server):
    """Let the application own process signals."""

    def install_signal_handlers(self) -> None:
        return None


def _admin_notifier(bot, admin_ids: frozenset[int]):
    from aiogram.exceptions import TelegramAPIError

    async def notify(text: str) -> None:
        for admin_id in sorted(admin_ids):
            try:
                await bot.send_message(admin_id, text)
            except TelegramAPIError:
                logger.warning("could not notify admin %s", admin_id, exc_info=True)

    return notify


async def run(settings: Settings) -> None:
    """Start every long-lived component and shut them down cleanly."""

    settings.ensure_directories()
    store = Database(settings.database_path)
    await store.connect()
    await store.initialize()
    paused = await store.downloads.mark_interrupted()
    if paused:
        logger.info("marked %s interrupted downloads as paused", paused)

    http_client = httpx.AsyncClient(timeout=httpx.Timeout(30.0, connect=10.0))
    aria2 = Aria2Client(
        settings.aria2_rpc_url,
        settings.aria2_secret,
        client=http_client,
        timeout=settings.aria2_timeout,
    )
    ytdlp = YtDlpRunner(
        settings.ytdlp_binary,
        max_duration=settings.max_duration_seconds,
        max_bytes=settings.max_download_bytes,
    )
    disk = DiskGuard(
        settings.download_dir,
        min_free_bytes=settings.min_free_bytes,
        min_free_after_bytes=settings.min_free_after_bytes,
        warn_percent=settings.disk_warn_percent,
        critical_percent=settings.disk_critical_percent,
    )
    links = SignedLinkService(
        settings.link_secret,
        settings.web_base_url,
        ttl_hours=settings.link_ttl_hours,
        max_uses=settings.link_max_uses,
    )
    manager = DownloadManager(
        settings, store, aria2, ytdlp, disk, links, http_client=http_client
    )
    bot = create_bot(settings)
    dispatcher = build_dispatcher(settings, store, manager, disk)

    notify = _admin_notifier(bot, settings.admin_ids)
    scheduler = build_scheduler(settings, store, disk, notify)
    scheduler.start()

    web_task: asyncio.Task[None] | None = None
    server: _QuietUvicornServer | None = None
    if settings.enable_web:
        web_app = create_app(settings, store, links, disk)
        server = _QuietUvicornServer(
            uvicorn.Config(
                web_app,
                host=settings.web_host,
                port=settings.web_port,
                log_level=settings.log_level.lower(),
                access_log=False,
                proxy_headers=True,
                forwarded_allow_ips="127.0.0.1",
            )
        )
        web_task = asyncio.create_task(server.serve(), name="web")
        logger.info("web companion listening on %s:%s", settings.web_host, settings.web_port)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    if threading.current_thread() is threading.main_thread():
        for signal_name in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(signal_name, stop_event.set)

    polling_task = asyncio.create_task(
        dispatcher.start_polling(
            bot,
            allowed_updates=dispatcher.resolve_used_update_types(),
            handle_signals=False,
            close_bot_session=False,
        ),
        name="polling",
    )
    logger.info("bot polling started")

    try:
        stop_task = asyncio.create_task(stop_event.wait(), name="stop")
        watched = {polling_task, stop_task}
        if web_task is not None:
            watched.add(web_task)
        done, _pending = await asyncio.wait(watched, return_when=asyncio.FIRST_COMPLETED)
        for finished_task in (polling_task, web_task):
            if (
                finished_task is not None
                and finished_task in done
                and finished_task.exception() is not None
            ):
                raise finished_task.exception()  # type: ignore[misc]
        stop_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await stop_task
    finally:
        await dispatcher.stop_polling()
        polling_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await polling_task
        await manager.shutdown()
        scheduler.shutdown(wait=False)
        if server is not None:
            server.should_exit = True
        if web_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await web_task
        await bot.session.close()
        await http_client.aclose()
        await store.close()
        logger.info("shutdown complete")


def cli(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Private Telegram console for torrent, HTTP, and media downloads."
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="validate configuration and exit without starting services",
    )
    args = parser.parse_args(argv)
    settings = Settings()
    try:
        validate_runtime(settings)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    if args.check:
        print(
            "configuration OK: "
            f"{len(settings.allowed_ids)} allowed users, "
            f"{len(settings.admin_ids)} admins, "
            f"web={'enabled' if settings.enable_web else 'disabled'}, "
            f"download_dir={settings.download_dir}"
        )
        return 0
    configure_logging(settings.log_level)
    try:
        asyncio.run(run(settings))
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(cli())
