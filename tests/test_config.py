"""Configuration parsing and runtime validation."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from config import (
    ConfigError,
    Settings,
    parse_id_list,
    validate_runtime,
)


def test_parse_id_list_accepts_commas_and_spaces() -> None:
    assert parse_id_list(" 1001,1002 1003\n1001 ") == frozenset({1001, 1002, 1003})


@pytest.mark.parametrize("value", ["abc", "1001,-5", "0"])
def test_parse_id_list_rejects_invalid_entries(value: str) -> None:
    with pytest.raises(ValueError):
        parse_id_list(value)
    assert parse_id_list(",") == frozenset()


def test_settings_properties_and_directories(settings: Settings, tmp_path) -> None:
    assert settings.allowed_ids == frozenset({1001, 1002})
    assert settings.admin_ids == frozenset({1001})
    assert settings.min_free_bytes == 0
    assert settings.upload_limit_bytes == 1024 * 1024
    settings.ensure_directories()
    assert settings.download_dir.is_dir()
    assert settings.database_path.parent.is_dir()


def test_runtime_validation_accepts_complete_settings(settings: Settings) -> None:
    validate_runtime(settings)


def test_runtime_validation_reports_all_problems(tmp_path) -> None:
    bad = Settings(
        bot_token="not-a-token",
        allowed_user_ids="",
        admin_user_ids="9000",
        link_secret="short",
        admin_api_token="",
        download_dir=tmp_path / "downloads",
        database_path=tmp_path / "db.sqlite3",
    )
    with pytest.raises(ConfigError) as excinfo:
        validate_runtime(bad)
    text = str(excinfo.value)
    assert "BOT_TOKEN" in text
    assert "ALLOWED_USER_IDS" in text
    assert "ADMIN_USER_IDS" in text
    assert "LINK_SECRET" in text
    assert "ADMIN_API_TOKEN" in text


def test_disk_threshold_order_is_validated(tmp_path) -> None:
    with pytest.raises(ValidationError):
        Settings(
            disk_warn_percent=5,
            disk_critical_percent=10,
            download_dir=tmp_path / "d",
            database_path=tmp_path / "x.db",
        )


def test_log_level_is_normalized(tmp_path) -> None:
    settings = Settings(
        log_level="debug",
        download_dir=tmp_path / "d",
        database_path=tmp_path / "x.db",
    )
    assert settings.log_level == "DEBUG"
    with pytest.raises(ValidationError):
        Settings(log_level="verbose", download_dir=tmp_path / "d", database_path=tmp_path / "x.db")
