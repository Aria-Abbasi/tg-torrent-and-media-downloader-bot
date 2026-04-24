"""Async Aria2 JSON-RPC client used for HTTP, magnet, and torrent jobs."""

from __future__ import annotations

import base64
import logging
import re
from collections.abc import Sequence
from typing import Any
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

_GID_PATTERN = re.compile(r"^[A-Za-z0-9]{1,64}$")
_OPTION_KEY_PATTERN = re.compile(r"^[a-z0-9-]+$")
_STATUS_VALUES = frozenset({"active", "waiting", "paused", "error", "complete", "removed"})


class Aria2Error(RuntimeError):
    """A JSON-RPC error returned by aria2."""

    def __init__(self, code: int | None, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"aria2 RPC error {code}: {message}")


class Aria2TimeoutError(Aria2Error):
    """The aria2 endpoint did not answer within the configured timeout."""


class Aria2ProtocolError(Aria2Error):
    """aria2 answered with an HTTP or JSON shape that cannot be trusted."""


class Aria2File(BaseModel):
    index: int = 0
    path: str = ""
    length: int = 0
    completed_length: int = 0
    selected: bool = True


class Aria2Status(BaseModel):
    gid: str
    status: str = "unknown"
    total_length: int = 0
    completed_length: int = 0
    download_speed: int = 0
    upload_speed: int = 0
    connections: int = 0
    eta_seconds: int | None = None
    error_message: str | None = None
    files: list[Aria2File] = Field(default_factory=list)
    directory: str | None = None

    @property
    def percent(self) -> float:
        if self.total_length <= 0:
            return 0.0
        return min(100.0, self.completed_length / self.total_length * 100.0)

    @property
    def is_terminal(self) -> bool:
        return self.status in {"complete", "error", "removed"}

    @property
    def output_path(self) -> str | None:
        for file in self.files:
            if file.path and file.selected:
                return file.path
        for file in self.files:
            if file.path:
                return file.path
        return None


class GlobalStat(BaseModel):
    download_speed: int = 0
    upload_speed: int = 0
    num_active: int = 0
    num_waiting: int = 0
    num_stopped: int = 0


class Aria2Version(BaseModel):
    version: str = ""
    enabled_features: list[str] = Field(default_factory=list)


def _as_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _as_status(payload: Any) -> Aria2Status:
    if not isinstance(payload, dict):
        raise Aria2ProtocolError(None, "tellStatus returned a non-object result")
    status = str(payload.get("status") or "unknown")
    if status not in _STATUS_VALUES:
        status = "unknown"
    files = []
    for item in payload.get("files") or []:
        if not isinstance(item, dict):
            continue
        files.append(
            Aria2File(
                index=_as_int(item.get("index")),
                path=str(item.get("path") or ""),
                length=_as_int(item.get("length")),
                completed_length=_as_int(item.get("completedLength")),
                selected=str(item.get("selected", "true")).lower() != "false",
            )
        )
    total = _as_int(payload.get("totalLength"))
    completed = _as_int(payload.get("completedLength"))
    speed = _as_int(payload.get("downloadSpeed"))
    eta: int | None = None
    if status == "active" and total > completed and speed > 0:
        eta = int((total - completed) / speed)
    return Aria2Status(
        gid=str(payload.get("gid") or ""),
        status=status,
        total_length=total,
        completed_length=completed,
        download_speed=speed,
        upload_speed=_as_int(payload.get("uploadSpeed")),
        connections=_as_int(payload.get("connections")),
        eta_seconds=eta,
        error_message=str(payload["errorMessage"]) if payload.get("errorMessage") else None,
        files=files,
        directory=str(payload["dir"]) if payload.get("dir") else None,
    )


def _validated_options(options: dict[str, str] | None) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in (options or {}).items():
        key_text = str(key)
        value_text = str(value)
        if not _OPTION_KEY_PATTERN.match(key_text):
            raise ValueError(f"invalid aria2 option name: {key_text!r}")
        if "\n" in value_text or "\r" in value_text:
            raise ValueError(f"aria2 option {key_text!r} contains a newline")
        cleaned[key_text] = value_text
    return cleaned


class Aria2Client:
    """Small typed wrapper around the aria2 JSON-RPC surface we use."""

    def __init__(
        self,
        rpc_url: str,
        secret: str = "",
        *,
        client: httpx.AsyncClient | None = None,
        timeout: float = 20.0,
    ) -> None:
        if not rpc_url.startswith(("http://", "https://")):
            raise ValueError("Aria2 RPC URL must be http(s)")
        self.rpc_url = rpc_url
        self._secret = secret
        self._client = client
        self._owns_client = client is None
        self.timeout = float(timeout)

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient()
        return self._client

    async def close(self) -> None:
        if self._owns_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    def _params(self, *params: Any) -> list[Any]:
        if self._secret:
            return [f"token:{self._secret}", *params]
        return list(params)

    async def _call(self, method: str, params: list[Any]) -> Any:
        request_id = uuid4().hex
        payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
        client = await self._get_client()
        logger.debug("aria2 rpc method=%s request=%s", method, request_id)
        try:
            response = await client.post(self.rpc_url, json=payload, timeout=self.timeout)
        except httpx.TimeoutException as exc:
            raise Aria2TimeoutError(None, f"{method} timed out after {self.timeout:.0f}s") from exc
        except httpx.HTTPError as exc:
            raise Aria2Error(None, f"{method} transport failure: {type(exc).__name__}") from exc

        if response.status_code != 200:
            raise Aria2ProtocolError(None, f"{method} returned HTTP {response.status_code}")
        try:
            data = response.json()
        except ValueError as exc:
            raise Aria2ProtocolError(None, f"{method} returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise Aria2ProtocolError(None, f"{method} returned an unexpected JSON document")
        error = data.get("error")
        if isinstance(error, dict):
            message = str(error.get("message") or "unknown aria2 error")[:500]
            raise Aria2Error(error.get("code"), message)
        if "result" not in data:
            raise Aria2ProtocolError(None, f"{method} response has no result")
        return data["result"]

    async def add_uri(self, uris: Sequence[str], options: dict[str, str] | None = None) -> str:
        cleaned = [str(uri).strip() for uri in uris if str(uri).strip()]
        if not cleaned:
            raise ValueError("at least one URI is required")
        result = await self._call("aria2.addUri", self._params(cleaned, _validated_options(options)))
        if not isinstance(result, str) or not _GID_PATTERN.match(result):
            raise Aria2ProtocolError(None, "addUri returned an invalid GID")
        return result

    async def add_torrent(self, torrent: bytes, options: dict[str, str] | None = None) -> str:
        if not torrent:
            raise ValueError("torrent payload is empty")
        encoded = base64.b64encode(torrent).decode("ascii")
        result = await self._call(
            "aria2.addTorrent", self._params(encoded, [], _validated_options(options))
        )
        if not isinstance(result, str) or not _GID_PATTERN.match(result):
            raise Aria2ProtocolError(None, "addTorrent returned an invalid GID")
        return result

    async def tell_status(self, gid: str, keys: Sequence[str] | None = None) -> Aria2Status:
        if not _GID_PATTERN.match(gid):
            raise ValueError("invalid aria2 GID")
        default_keys = [
            "gid",
            "status",
            "totalLength",
            "completedLength",
            "downloadSpeed",
            "uploadSpeed",
            "connections",
            "errorMessage",
            "files",
            "dir",
        ]
        result = await self._call(
            "aria2.tellStatus", self._params(gid, list(keys) if keys else default_keys)
        )
        return _as_status(result)

    async def pause(self, gid: str) -> str:
        return await self._simple("aria2.pause", gid)

    async def unpause(self, gid: str) -> str:
        return await self._simple("aria2.unpause", gid)

    async def remove(self, gid: str) -> str:
        return await self._simple("aria2.remove", gid)

    async def _simple(self, method: str, gid: str) -> str:
        if not _GID_PATTERN.match(gid):
            raise ValueError("invalid aria2 GID")
        result = await self._call(method, self._params(gid))
        if not isinstance(result, str):
            raise Aria2ProtocolError(None, f"{method} returned an invalid GID")
        return result

    async def get_global_stat(self) -> GlobalStat:
        result = await self._call("aria2.getGlobalStat", self._params())
        if not isinstance(result, dict):
            raise Aria2ProtocolError(None, "getGlobalStat returned a non-object result")
        return GlobalStat(
            download_speed=_as_int(result.get("downloadSpeed")),
            upload_speed=_as_int(result.get("uploadSpeed")),
            num_active=_as_int(result.get("numActive")),
            num_waiting=_as_int(result.get("numWaiting")),
            num_stopped=_as_int(result.get("numStopped")),
        )

    async def get_version(self) -> Aria2Version:
        result = await self._call("aria2.getVersion", self._params())
        if not isinstance(result, dict):
            raise Aria2ProtocolError(None, "getVersion returned a non-object result")
        features = result.get("enabledFeatures") or []
        return Aria2Version(
            version=str(result.get("version") or ""),
            enabled_features=[str(item) for item in features if isinstance(item, str)],
        )
