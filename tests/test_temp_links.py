"""Signed link creation, verification, tampering, and expiry."""

from __future__ import annotations

import pytest

from web.temp_links import LinkError, SignedLinkService

SECRET = "k" * 48


def service(**kwargs) -> SignedLinkService:
    return SignedLinkService(
        SECRET, "http://testserver/", ttl_hours=6, max_uses=1, **kwargs
    )


def test_create_and_verify_round_trip() -> None:
    links = service()
    signed = links.create(download_id="job1", user_id=1001, filename="movie.mp4")
    assert signed.url.startswith("http://testserver/d/")
    payload = links.verify(signed.token)
    assert payload.download_id == "job1"
    assert payload.user_id == 1001
    assert payload.filename == "movie.mp4"
    assert payload.max_uses == 1
    assert links.url_for(signed.token) == signed.url


def test_tampered_token_is_rejected() -> None:
    links = service()
    signed = links.create(download_id="job1", user_id=1001, filename="a.bin")
    body, signature = signed.token.split(".")
    tampered = body[:-2] + ("AA" if body[-2:] != "AA" else "BB") + "." + signature
    with pytest.raises(LinkError) as excinfo:
        links.verify(tampered)
    assert excinfo.value.status_code == 404
    with pytest.raises(LinkError):
        links.verify("garbage")
    with pytest.raises(LinkError):
        links.verify(signed.token + ".extra")


def test_expired_link_returns_410() -> None:
    links = service()
    signed = links.create(
        download_id="job1", user_id=1001, filename="a.bin", now=1000, ttl_seconds=10
    )
    assert links.verify(signed.token, now=1005).download_id == "job1"
    with pytest.raises(LinkError) as excinfo:
        links.verify(signed.token, now=1010)
    assert excinfo.value.status_code == 410


def test_traversal_filenames_are_rejected() -> None:
    links = service()
    for filename in (
        "../secret",
        "a/b",
        "a\\b",
        "",
        "..",
        ".",
        "a\nb",
        "a\x7fb",
    ):
        with pytest.raises(LinkError):
            links.create(download_id="job", user_id=1001, filename=filename)


def test_short_secret_is_rejected() -> None:
    with pytest.raises(ValueError):
        SignedLinkService("short", "http://localhost")


def test_custom_ttl_and_max_uses() -> None:
    links = service()
    signed = links.create(
        download_id="job1", user_id=1001, filename="a.bin", ttl_seconds=60, max_uses=3
    )
    assert signed.payload.max_uses == 3
    assert links.verify(signed.token, now=signed.payload.expires_at - 1).max_uses == 3
    with pytest.raises(LinkError):
        links.verify(signed.token, now=signed.payload.expires_at)
