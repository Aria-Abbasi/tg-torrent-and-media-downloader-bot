"""Signed, expiring download links with constant-time verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

from pydantic import BaseModel, Field, ValidationError

MIN_SECRET_LENGTH = 32


class LinkError(Exception):
    """A signed link is malformed, tampered with, or expired."""

    def __init__(self, status_code: int, message: str = "This download link is not valid.") -> None:
        self.status_code = status_code
        self.message = message
        super().__init__(message)


class LinkPayload(BaseModel):
    download_id: str = Field(min_length=1, max_length=64)
    user_id: int = Field(gt=0)
    filename: str = Field(min_length=1, max_length=255)
    expires_at: int = Field(gt=0)
    jti: str = Field(min_length=8, max_length=64)
    max_uses: int = Field(default=1, ge=1, le=100)


@dataclass(frozen=True, slots=True)
class SignedLink:
    token: str
    url: str
    payload: LinkPayload


def _b64encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(value + padding)
    except (ValueError, TypeError) as exc:
        raise LinkError(404) from exc


def safe_link_filename(filename: str) -> str:
    """Reject anything that is not a single, plain filename."""

    candidate = Path(str(filename))
    if (
        not filename
        or candidate.name != filename
        or filename in {".", ".."}
        or "/" in filename
        or "\\" in filename
        or "\x00" in filename
        or any(ord(character) < 32 or ord(character) == 127 for character in filename)
        or len(filename) > 255
    ):
        raise LinkError(404, "This download link is not valid.")
    return filename


class SignedLinkService:
    """Create and verify HMAC-SHA256 links without storing secrets in URLs."""

    def __init__(
        self,
        secret: str,
        base_url: str,
        *,
        ttl_hours: int = 6,
        max_uses: int = 1,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if len(secret) < MIN_SECRET_LENGTH:
            raise ValueError(f"LINK_SECRET must be at least {MIN_SECRET_LENGTH} characters")
        if ttl_hours < 1:
            raise ValueError("link TTL must be at least one hour")
        if max_uses < 1:
            raise ValueError("link max uses must be at least one")
        self._secret = secret.encode("utf-8")
        self.base_url = base_url.rstrip("/")
        self.ttl_seconds = int(ttl_hours) * 3600
        self.max_uses = int(max_uses)
        self._clock = clock

    def _sign(self, body: str) -> str:
        digest = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        return _b64encode(digest)

    def create(
        self,
        *,
        download_id: str,
        user_id: int,
        filename: str,
        now: float | None = None,
        ttl_seconds: int | None = None,
        max_uses: int | None = None,
    ) -> SignedLink:
        safe_name = safe_link_filename(filename)
        issued = int(now if now is not None else self._clock())
        ttl = int(ttl_seconds if ttl_seconds is not None else self.ttl_seconds)
        if ttl < 1:
            raise ValueError("link TTL must be positive")
        uses = int(max_uses if max_uses is not None else self.max_uses)
        if uses < 1 or uses > 100:
            raise ValueError("link max uses must be between 1 and 100")
        payload = LinkPayload(
            download_id=download_id,
            user_id=int(user_id),
            filename=safe_name,
            expires_at=issued + ttl,
            jti=secrets.token_urlsafe(16),
            max_uses=uses,
        )
        body = _b64encode(
            json.dumps(payload.model_dump(), separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        token = f"{body}.{self._sign(body)}"
        return SignedLink(
            token=token,
            url=f"{self.base_url}/d/{token}",
            payload=payload,
        )

    def verify(self, token: str, now: float | None = None) -> LinkPayload:
        if not token or token.count(".") != 1 or len(token) > 2048:
            raise LinkError(404)
        body, signature = token.split(".", 1)
        expected = self._sign(body)
        if not hmac.compare_digest(signature, expected):
            raise LinkError(404)
        try:
            raw = json.loads(_b64decode(body).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise LinkError(404) from exc
        if not isinstance(raw, dict):
            raise LinkError(404)
        try:
            payload = LinkPayload.model_validate(raw)
        except ValidationError as exc:
            raise LinkError(404) from exc
        try:
            safe_link_filename(payload.filename)
        except LinkError:
            raise LinkError(404) from None
        moment = int(now if now is not None else self._clock())
        if payload.expires_at <= moment:
            raise LinkError(410, "This download link has expired.")
        return payload

    def url_for(self, token: str) -> str:
        return f"{self.base_url}/d/{quote(token, safe='')}"
