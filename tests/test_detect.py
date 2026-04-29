"""URL classification and unsafe-target rejection."""

from __future__ import annotations

import pytest

from engine.detect import (
    SourceError,
    SourceKind,
    canonical_ip_address,
    detect_source,
    ensure_public_target,
    filename_from_url,
    is_media_host,
    is_private_host,
)

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40 + "&dn=Example"


def test_direct_http_file_is_detected() -> None:
    source = detect_source("https://example.com/files/archive.ZIP?token=abc")
    assert source.kind is SourceKind.HTTP_FILE
    assert source.filename == "archive.ZIP"


def test_media_host_and_extensionless_url_are_media() -> None:
    assert detect_source("https://www.youtube.com/watch?v=abc").kind is SourceKind.MEDIA
    assert detect_source("https://youtu.be/abc").kind is SourceKind.MEDIA
    assert detect_source("https://example.com/watch").kind is SourceKind.MEDIA
    assert is_media_host("music.youtube.com")


def test_magnet_requires_btih_hash() -> None:
    assert detect_source(MAGNET).kind is SourceKind.MAGNET
    with pytest.raises(SourceError):
        detect_source("magnet:?dn=no-hash")
    with pytest.raises(SourceError):
        detect_source("magnet:?xt=urn:btih:zzz")


def test_torrent_url_is_detected() -> None:
    source = detect_source("https://example.com/ubuntu.torrent")
    assert source.kind is SourceKind.TORRENT
    assert source.filename == "ubuntu.torrent"


def test_unknown_extension_is_treated_as_file() -> None:
    assert detect_source("https://example.com/blob.weird").kind is SourceKind.HTTP_FILE


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ssh://example.com/x",
        "ftp://example.com/x.zip",
        "javascript:alert(1)",
    ],
)
def test_unsupported_schemes_are_rejected(url: str) -> None:
    with pytest.raises(SourceError):
        detect_source(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8080/file.zip",
        "http://192.168.1.10/file.zip",
        "http://[::1]/file.zip",
        "http://localhost/file.zip",
        "http://printer.local/file.zip",
        "http://intranet/file.zip",
    ],
)
def test_private_targets_are_blocked_by_default(url: str) -> None:
    with pytest.raises(SourceError):
        detect_source(url)
    assert detect_source(url, allow_private_targets=True).kind is SourceKind.HTTP_FILE


def test_credentials_in_url_are_rejected() -> None:
    with pytest.raises(SourceError):
        detect_source("https://user:pass@example.com/file.zip")


def test_url_with_whitespace_or_empty_is_rejected() -> None:
    with pytest.raises(SourceError):
        detect_source("   ")
    with pytest.raises(SourceError):
        detect_source("https://example.com/a b.zip")


def test_filename_from_url_percent_decodes() -> None:
    assert filename_from_url("https://example.com/my%20file.zip") == "my file.zip"
    assert filename_from_url("https://example.com/") is None


def test_private_host_classification() -> None:
    assert is_private_host("10.0.0.1")
    assert is_private_host("localhost")
    assert is_private_host("host")
    assert not is_private_host("example.com")


@pytest.mark.parametrize(
    "url",
    [
        "http://127.1/file.zip",
        "http://0x7f000001/file.zip",
        "http://017700000001/file.zip",
        "http://2130706433/file.zip",
        "http://[::ffff:127.0.0.1]/file.zip",
    ],
)
def test_numeric_ipv4_shorthands_are_blocked(url: str) -> None:
    with pytest.raises(SourceError):
        detect_source(url)
    assert canonical_ip_address(url.split("//", 1)[1].split("/", 1)[0]) is not None


async def test_ensure_public_target_checks_resolved_addresses() -> None:
    async def public(host: str):
        return {"93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"}

    async def private(host: str):
        return {"10.0.0.5"}

    await ensure_public_target("https://example.com/a.zip", resolver=public)
    with pytest.raises(SourceError):
        await ensure_public_target("https://safe-looking.example/a.zip", resolver=private)
    await ensure_public_target(
        "https://safe-looking.example/a.zip",
        allow_private_targets=True,
        resolver=private,
    )
    with pytest.raises(SourceError):
        await ensure_public_target("http://127.1/a.zip", resolver=public)
