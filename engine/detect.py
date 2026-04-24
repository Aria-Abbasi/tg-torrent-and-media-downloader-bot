"""URL classification and SSRF-oriented target validation.

Classification is offline and deterministic. Hostnames that are not literal
addresses are additionally resolved by ensure_public_target() immediately before
a network adapter is called, so a name that resolves to a private address is
rejected without slowing down ordinary paste handling.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable, Iterable
from enum import StrEnum
from pathlib import PurePosixPath
from urllib.parse import parse_qs, unquote, urlparse

from pydantic import BaseModel

MAGNET_HASH = re.compile(r"^urn:btih:([A-Fa-f0-9]{40}|[A-Za-z2-7]{32})$")

DIRECT_EXTENSIONS = frozenset(
    {
        ".7z",
        ".apk",
        ".avi",
        ".bin",
        ".bz2",
        ".deb",
        ".dmg",
        ".epub",
        ".flac",
        ".gz",
        ".img",
        ".iso",
        ".m4a",
        ".m4v",
        ".mkv",
        ".mov",
        ".mp3",
        ".mp4",
        ".mpeg",
        ".mpg",
        ".ogg",
        ".opus",
        ".pdf",
        ".rar",
        ".rpm",
        ".tar",
        ".tbz2",
        ".tgz",
        ".txt",
        ".wav",
        ".webm",
        ".wma",
        ".xz",
        ".zip",
    }
)

MEDIA_HOSTS = (
    "archive.org",
    "bilibili.com",
    "dailymotion.com",
    "facebook.com",
    "instagram.com",
    "odysee.com",
    "reddit.com",
    "rumble.com",
    "soundcloud.com",
    "tiktok.com",
    "twitch.tv",
    "twitter.com",
    "vimeo.com",
    "vk.com",
    "x.com",
    "youtu.be",
    "youtube.com",
)

_PRIVATE_SUFFIXES = (".internal", ".local", ".localhost", ".localdomain")
_PRIVATE_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})
HostResolver = Callable[[str], Awaitable[Iterable[str]]]


class SourceError(ValueError):
    """Raised when a user-supplied target is unsupported or unsafe."""


class SourceKind(StrEnum):
    HTTP_FILE = "http_file"
    MAGNET = "magnet"
    TORRENT = "torrent"
    MEDIA = "media"


class Source(BaseModel):
    """A validated download target."""

    url: str
    kind: SourceKind
    filename: str | None = None


def canonical_ip_address(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Canonicalize every numeric IPv4 spelling, including 127.1 and 0x7f000001."""

    normalized = host.strip().lower().strip("[]").rstrip(".")
    if not normalized:
        return None
    try:
        return ipaddress.ip_address(normalized)
    except ValueError:
        try:
            return ipaddress.ip_address(socket.inet_ntoa(socket.inet_aton(normalized)))
        except (OSError, ValueError):
            return None


def is_private_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Treat IPv4-mapped IPv6 and every reserved range as non-public."""

    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    return not address.is_global


def is_private_host(host: str) -> bool:
    """Return True for loopback, private, link-local, or internal hostnames."""

    normalized = host.strip().lower().rstrip(".")
    if not normalized:
        return True
    if normalized in _PRIVATE_NAMES or normalized.endswith(_PRIVATE_SUFFIXES):
        return True
    address = canonical_ip_address(normalized)
    if address is not None:
        return is_private_address(address)
    # A bare hostname without a dot usually points at a LAN machine.
    return "." not in normalized


async def resolve_host_addresses(host: str, resolver: HostResolver | None = None) -> set[str]:
    """Resolve a hostname through an injected resolver or the system resolver."""

    if resolver is not None:
        return {str(value) for value in await resolver(host)}
    loop = asyncio.get_running_loop()
    infos = await asyncio.wait_for(
        loop.getaddrinfo(host, None, type=socket.SOCK_STREAM), timeout=5.0
    )
    return {str(info[4][0]) for info in infos}


async def ensure_public_target(
    url: str,
    *,
    allow_private_targets: bool = False,
    resolver: HostResolver | None = None,
) -> None:
    """Reject a target whose host is, or currently resolves to, a private address.

    Magnets are peer-to-peer and have no HTTP host to resolve; their payload was
    already validated by detect_source().
    """

    if allow_private_targets:
        return
    parsed = urlparse(url)
    if parsed.scheme.lower() == "magnet":
        return
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise SourceError("The URL does not contain a hostname.")
    if is_private_host(host):
        raise SourceError(
            "Private and loopback hosts are blocked. Set ALLOW_PRIVATE_TARGETS=true "
            "to permit downloads from the local network."
        )
    if canonical_ip_address(host) is not None:
        return
    try:
        addresses = await resolve_host_addresses(host, resolver)
    except (OSError, TimeoutError) as exc:
        raise SourceError(f"Could not resolve host: {host}") from exc
    if not addresses:
        raise SourceError(f"Could not resolve host: {host}")
    for raw_address in addresses:
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError:
            continue
        if is_private_address(address):
            raise SourceError(
                "The hostname resolves to a private address; set "
                "ALLOW_PRIVATE_TARGETS=true only if that is intentional."
            )


def _host_matches(host: str, candidate: str) -> bool:
    return host == candidate or host.endswith("." + candidate)


def is_media_host(host: str) -> bool:
    return any(_host_matches(host, candidate) for candidate in MEDIA_HOSTS)


def _extension(url: str) -> str:
    path = unquote(urlparse(url).path)
    return PurePosixPath(path).suffix.lower()


def filename_from_url(url: str) -> str | None:
    """Return the percent-decoded last path segment, if any."""

    path = unquote(urlparse(url).path)
    name = PurePosixPath(path).name.strip()
    return name or None


def detect_source(url: str, *, allow_private_targets: bool = False) -> Source:
    """Classify a user-supplied string as a media page, file, torrent, or magnet."""

    raw = (url or "").strip()
    if not raw:
        raise SourceError("The URL is empty.")
    if len(raw) > 4096:
        raise SourceError("The URL is longer than 4096 characters.")
    if any(character.isspace() for character in raw):
        raise SourceError("The URL must not contain whitespace.")

    parsed = urlparse(raw)
    scheme = parsed.scheme.lower()
    if scheme == "magnet":
        params = parse_qs(parsed.query)
        if not any(MAGNET_HASH.match(value) for value in params.get("xt", [])):
            raise SourceError("Magnet links must contain a valid urn:btih hash.")
        return Source(url=raw, kind=SourceKind.MAGNET)

    if scheme not in {"http", "https"}:
        raise SourceError("Only http://, https://, and magnet: links are supported.")

    host = (parsed.hostname or "").lower()
    if not host:
        raise SourceError("The URL does not contain a hostname.")
    if parsed.username or parsed.password:
        raise SourceError("URLs with embedded credentials are not accepted.")
    if not allow_private_targets and is_private_host(host):
        raise SourceError(
            "Private and loopback hosts are blocked. Set ALLOW_PRIVATE_TARGETS=true "
            "to permit downloads from the local network."
        )

    extension = _extension(raw)
    if extension == ".torrent":
        return Source(url=raw, kind=SourceKind.TORRENT, filename=filename_from_url(raw))
    if extension in DIRECT_EXTENSIONS:
        return Source(url=raw, kind=SourceKind.HTTP_FILE, filename=filename_from_url(raw))
    if is_media_host(host):
        return Source(url=raw, kind=SourceKind.MEDIA, filename=filename_from_url(raw))
    if extension:
        # Unknown extensions that are not a known video page are treated as files;
        # aria2 can still fetch them, and the user sees an explicit confirmation.
        return Source(url=raw, kind=SourceKind.HTTP_FILE, filename=filename_from_url(raw))
    return Source(url=raw, kind=SourceKind.MEDIA, filename=filename_from_url(raw))
