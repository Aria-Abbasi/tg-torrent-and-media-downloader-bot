"""Entrypoint check mode and the global error handler."""

from __future__ import annotations

from aiogram import Router
from aiogram.filters import Command
from conftest import feed, make_message_update

from main import cli

TOKEN = "123456789:" + "A" * 35


def _set_valid_env(monkeypatch, tmp_path) -> None:
    values = {
        "BOT_TOKEN": TOKEN,
        "ALLOWED_USER_IDS": "1001",
        "ADMIN_USER_IDS": "1001",
        "LINK_SECRET": "l" * 40,
        "ADMIN_API_TOKEN": "a" * 20,
        "DOWNLOAD_DIR": str(tmp_path / "downloads"),
        "DATABASE_PATH": str(tmp_path / "db.sqlite3"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)


def test_cli_check_mode_validates_without_secrets(monkeypatch, tmp_path, capsys) -> None:
    _set_valid_env(monkeypatch, tmp_path)
    assert cli(["--check"]) == 0
    output = capsys.readouterr().out
    assert "configuration OK" in output
    assert "1 allowed users" in output
    assert "l" * 40 not in output
    assert "a" * 20 not in output


def test_cli_check_mode_rejects_bad_configuration(monkeypatch, tmp_path, capsys) -> None:
    _set_valid_env(monkeypatch, tmp_path)
    monkeypatch.setenv("BOT_TOKEN", "not-a-token")
    monkeypatch.setenv("ALLOWED_USER_IDS", "")
    assert cli(["--check"]) == 2
    error = capsys.readouterr().err
    assert "configuration error" in error
    assert "BOT_TOKEN" in error


async def test_global_error_handler_is_safe(dispatcher, bot) -> None:
    router = Router(name="boom")

    async def boom(message) -> None:
        raise RuntimeError("super secret stack detail")

    router.message.register(boom, Command("boom"))
    dispatcher.include_router(router)
    dispatcher.sub_routers.remove(router)
    dispatcher.sub_routers.insert(0, router)
    await feed(dispatcher, bot, make_message_update("/boom"))
    texts = bot.session_recorder.sent_texts()
    assert texts
    assert "Something went wrong" in texts[-1]
    assert "super secret" not in texts[-1]
    assert "Traceback" not in texts[-1]
