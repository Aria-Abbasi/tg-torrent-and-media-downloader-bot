"""Application configuration.

Configuration is parsed from environment variables (and an optional .env file)
with pydantic-settings. Construction never requires a live Telegram token so the
package imports cleanly in tooling and tests. The runtime entrypoint calls
validate_runtime() before starting any long-lived service.
"""

from __future__ import annotations

import re
from pathlib import Path

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BOT_TOKEN_PATTERN = re.compile(r"^[0-9]{5,}:[A-Za-z0-9_-]{20,}$")


class ConfigError(RuntimeError):
    """Raised when required runtime configuration is missing or unsafe."""


def parse_id_list(raw: str) -> frozenset[int]:
    """Parse a comma/space separated list of Telegram numeric user IDs."""

    items = [part.strip() for part in re.split(r"[,\s]+", raw.strip()) if part.strip()]
    parsed: set[int] = set()
    for item in items:
        try:
            value = int(item)
        except ValueError as exc:
            raise ValueError(f"invalid Telegram user id: {item!r}") from exc
        if value <= 0:
            raise ValueError(f"Telegram user ids must be positive: {item!r}")
        parsed.add(value)
    return frozenset(parsed)


class Settings(BaseSettings):
    """Typed runtime settings for the bot, download engines, web server, and scheduler."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    bot_token: str = ""
    allowed_user_ids: str = ""
    admin_user_ids: str = ""

    download_dir: Path = Path("./downloads")
    database_path: Path = Path("./data/downloader.db")
    max_download_gb: float = Field(default=20.0, ge=0)
    max_duration_seconds: int = Field(default=4 * 3600, ge=0)
    telegram_upload_limit_mb: int = Field(default=49, ge=0, le=4000)

    aria2_rpc_url: str = "http://127.0.0.1:6800/jsonrpc"
    aria2_secret: str = ""
    aria2_poll_interval: float = Field(default=2.0, gt=0, le=60)
    aria2_timeout: float = Field(default=20.0, gt=0, le=300)

    ytdlp_binary: str = "yt-dlp"

    allow_private_targets: bool = False
    min_free_gb: float = Field(default=2.0, ge=0)
    min_free_after_bytes: int = Field(default=512 * 1024 * 1024, ge=0)
    disk_warn_percent: float = Field(default=10.0, ge=0, le=100)
    disk_critical_percent: float = Field(default=5.0, ge=0, le=100)
    cleanup_ttl_hours: int = Field(default=72, ge=1)
    cleanup_interval_minutes: int = Field(default=30, ge=1)

    enable_web: bool = True
    web_host: str = "0.0.0.0"
    web_port: int = Field(default=8081, ge=1, le=65535)
    web_base_url: str = "http://127.0.0.1:8081"
    admin_api_token: str = ""

    link_secret: str = ""
    link_ttl_hours: int = Field(default=6, ge=1, le=720)
    link_max_uses: int = Field(default=1, ge=1, le=100)

    progress_edit_interval: float = Field(default=2.5, gt=0, le=60)
    scheduler_timezone: str = "UTC"
    log_level: str = "INFO"

    @field_validator("log_level")
    @classmethod
    def _normalize_log_level(cls, value: str) -> str:
        level = value.strip().upper()
        allowed = {"CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"}
        if level not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}")
        return level

    @field_validator("aria2_rpc_url")
    @classmethod
    def _validate_rpc_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("ARIA2_RPC_URL must be an http(s) URL")
        return value

    @field_validator("web_base_url")
    @classmethod
    def _validate_base_url(cls, value: str) -> str:
        if not value.startswith(("http://", "https://")):
            raise ValueError("WEB_BASE_URL must be an http(s) URL")
        return value.rstrip("/")

    @field_validator("web_host")
    @classmethod
    def _validate_web_host(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("WEB_HOST must not be empty")
        return value.strip()

    @field_validator("download_dir", "database_path")
    @classmethod
    def _validate_path(cls, value: Path) -> Path:
        text = str(value).strip()
        if not text:
            raise ValueError("paths must not be empty")
        return Path(text)

    @model_validator(mode="after")
    def _check_threshold_order(self) -> Settings:
        if self.disk_critical_percent > self.disk_warn_percent:
            raise ValueError("DISK_CRITICAL_PERCENT must not exceed DISK_WARN_PERCENT")
        return self

    @property
    def allowed_ids(self) -> frozenset[int]:
        return parse_id_list(self.allowed_user_ids)

    @property
    def admin_ids(self) -> frozenset[int]:
        return parse_id_list(self.admin_user_ids)

    @property
    def min_free_bytes(self) -> int:
        return int(self.min_free_gb * 1024**3)

    @property
    def max_download_bytes(self) -> int:
        return int(self.max_download_gb * 1024**3)

    @property
    def upload_limit_bytes(self) -> int:
        return int(self.telegram_upload_limit_mb) * 1024 * 1024

    def ensure_directories(self) -> None:
        """Create the download root and the database parent directory."""

        self.download_dir.mkdir(parents=True, exist_ok=True)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)


def validate_runtime(settings: Settings) -> None:
    """Validate settings that are only required by a live process.

    Raises ConfigError with every detected problem instead of failing one field
    at a time, which makes a misconfigured deployment easy to repair.
    """

    problems: list[str] = []
    if not BOT_TOKEN_PATTERN.match(settings.bot_token):
        problems.append("BOT_TOKEN is missing or is not a Telegram bot token")

    try:
        allowed = settings.allowed_ids
        admins = settings.admin_ids
    except ValueError as exc:
        problems.append(str(exc))
        allowed, admins = frozenset(), frozenset()

    if not allowed:
        problems.append("ALLOWED_USER_IDS must contain at least one Telegram user id")
    if not admins:
        problems.append("ADMIN_USER_IDS must contain at least one Telegram user id")
    if not admins.issubset(allowed):
        problems.append("every ADMIN_USER_IDS entry must also appear in ALLOWED_USER_IDS")
    if len(settings.link_secret) < 32:
        problems.append("LINK_SECRET must be at least 32 characters")
    if settings.enable_web and len(settings.admin_api_token) < 16:
        problems.append("ADMIN_API_TOKEN must be at least 16 characters when ENABLE_WEB=true")
    if (
        settings.max_download_gb > 0
        and settings.min_free_gb
        and settings.min_free_bytes >= settings.max_download_bytes
    ):
        problems.append("MIN_FREE_GB must be smaller than MAX_DOWNLOAD_GB")
    try:
        from zoneinfo import ZoneInfo

        ZoneInfo(settings.scheduler_timezone)
    except Exception:
        problems.append("SCHEDULER_TIMEZONE is not a valid IANA time zone")

    if problems:
        raise ConfigError("; ".join(problems))
