"""Aria2 JSON-RPC lifecycle against a mocked HTTP transport."""

from __future__ import annotations

import base64
import json

import httpx
import pytest

from engine.aria2_rpc import (
    Aria2Client,
    Aria2Error,
    Aria2ProtocolError,
    Aria2TimeoutError,
)

RPC_URL = "http://aria2.test/jsonrpc"
SECRET = "top-secret-token"


def response(result=None, *, error=None, status=200):
    payload = {"jsonrpc": "2.0", "id": "1"}
    if error is not None:
        payload["error"] = error
    else:
        payload["result"] = result
    return httpx.Response(status, json=payload)


def make_client(handler, secret=SECRET):
    requests: list[dict] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        requests.append(json.loads(request.content))
        return handler(requests[-1])

    http = httpx.AsyncClient(transport=httpx.MockTransport(wrapped))
    client = Aria2Client(RPC_URL, secret, client=http)
    return client, http, requests


async def test_add_uri_prepends_token_and_options() -> None:
    client, http, requests = make_client(lambda payload: response("0123456789abcdef"))
    gid = await client.add_uri(
        ["https://example.com/a.bin", "https://mirror.example.com/a.bin"],
        {"dir": "/data", "out": "a.bin"},
    )
    assert gid == "0123456789abcdef"
    call = requests[0]
    assert call["method"] == "aria2.addUri"
    assert call["params"][0] == f"token:{SECRET}"
    assert call["params"][1] == [
        "https://example.com/a.bin",
        "https://mirror.example.com/a.bin",
    ]
    assert call["params"][2] == {"dir": "/data", "out": "a.bin"}
    await http.aclose()


async def test_add_uri_without_secret_omits_token() -> None:
    client, http, requests = make_client(lambda payload: response("0123456789abcdef"), secret="")
    await client.add_uri(["https://example.com/a.bin"])
    assert "token:" not in str(requests[0]["params"])
    await http.aclose()


async def test_add_torrent_base64_encodes_bytes() -> None:
    client, http, requests = make_client(lambda payload: response("fedcba9876543210"))
    torrent = b"d8:announce4:http4:teste"
    gid = await client.add_torrent(torrent, {"dir": "/data"})
    assert gid == "fedcba9876543210"
    encoded = requests[0]["params"][1]
    assert base64.b64decode(encoded) == torrent
    assert requests[0]["params"][2] == []
    await http.aclose()


async def test_tell_status_parses_fields_and_derives_eta() -> None:
    payload = {
        "gid": "0123456789abcdef",
        "status": "active",
        "totalLength": "1000",
        "completedLength": "400",
        "downloadSpeed": "100",
        "uploadSpeed": "5",
        "connections": "8",
        "errorMessage": "",
        "dir": "/data",
        "files": [
            {"index": "1", "path": "/data/file.bin", "length": "1000", "completedLength": "400",
             "selected": "true"}
        ],
    }
    client, http, requests = make_client(lambda request: response(payload))
    status = await client.tell_status("0123456789abcdef")
    assert status.total_length == 1000
    assert status.completed_length == 400
    assert status.download_speed == 100
    assert status.connections == 8
    assert status.eta_seconds == 6
    assert status.output_path == "/data/file.bin"
    assert status.percent == 40.0
    assert requests[0]["method"] == "aria2.tellStatus"
    await http.aclose()


async def test_rpc_error_is_propagated() -> None:
    client, http, _ = make_client(
        lambda request: response(error={"code": 1, "message": "Unauthorized"})
    )
    with pytest.raises(Aria2Error) as excinfo:
        await client.pause("0123456789abcdef")
    assert excinfo.value.code == 1
    assert "Unauthorized" in excinfo.value.message
    await http.aclose()


async def test_timeout_raises_specific_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("too slow", request=request)

    client, http, _ = make_client(handler)
    with pytest.raises(Aria2TimeoutError):
        await client.get_global_stat()
    await http.aclose()


async def test_invalid_json_and_http_errors_are_protocol_errors() -> None:
    client, http, _ = make_client(lambda request: httpx.Response(200, text="not json"))
    with pytest.raises(Aria2ProtocolError):
        await client.get_version()
    await http.aclose()

    client, http, _ = make_client(lambda request: httpx.Response(500, text="nope"))
    with pytest.raises(Aria2ProtocolError):
        await client.get_version()
    await http.aclose()


async def test_pause_unpause_remove_and_stats() -> None:
    calls: list[str] = []

    def handler(payload):
        calls.append(payload["method"])
        if payload["method"] == "aria2.getGlobalStat":
            return response({"downloadSpeed": "10", "uploadSpeed": "2", "numActive": "1",
                             "numWaiting": "3", "numStopped": "4"})
        if payload["method"] == "aria2.getVersion":
            return response({"version": "1.36.0", "enabledFeatures": ["Async DNS"]})
        return response(payload["params"][-1])

    client, http, _ = make_client(handler)
    gid = "0123456789abcdef"
    assert await client.pause(gid) == gid
    assert await client.unpause(gid) == gid
    assert await client.remove(gid) == gid
    stats = await client.get_global_stat()
    assert stats.download_speed == 10
    assert stats.num_waiting == 3
    version = await client.get_version()
    assert version.version == "1.36.0"
    assert calls == [
        "aria2.pause",
        "aria2.unpause",
        "aria2.remove",
        "aria2.getGlobalStat",
        "aria2.getVersion",
    ]
    await http.aclose()


async def test_invalid_gid_and_options_are_rejected() -> None:
    client, http, _ = make_client(lambda request: response("0123456789abcdef"))
    with pytest.raises(ValueError):
        await client.tell_status("bad gid!")
    with pytest.raises(ValueError):
        await client.add_uri(["https://example.com/a"], {"bad key": "x"})
    with pytest.raises(ValueError):
        await client.add_uri(["https://example.com/a"], {"dir": "line\nbreak"})
    await http.aclose()


async def test_secret_never_appears_in_logs(caplog) -> None:
    caplog.set_level("DEBUG")
    client, http, _ = make_client(lambda request: response("0123456789abcdef"))
    await client.add_uri(["https://example.com/a"])
    assert SECRET not in caplog.text
    await http.aclose()
