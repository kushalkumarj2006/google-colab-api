import base64
import json

import pytest

from colabapi import contents as contents_mod
from colabapi import net
from conftest import HttpRecorder

BASE = "https://proxy.example.test"
TOKEN = "proxy-token-secret"


def client():
    return contents_mod.ContentsClient(BASE, TOKEN)


async def test_list_dir_uses_contents_api_with_token_params(monkeypatch):
    captured = {}

    def responder(method, url, headers, json_body, params):
        captured.update({"method": method, "url": url, "params": params})
        return 200, json.dumps({"name": "content", "type": "directory",
                                "content": [{"name": "a.txt", "type": "file"}]})

    HttpRecorder(responder, monkeypatch)
    result = await client().list_dir("content")
    assert result["content"][0]["name"] == "a.txt"
    assert captured["method"] == "GET"
    assert captured["url"] == f"{BASE}/api/contents/content"
    assert captured["params"]["authuser"] == "0"
    assert captured["params"]["colab-runtime-proxy-token"] == TOKEN


async def test_upload_puts_base64_payload(monkeypatch):
    captured = {}

    def responder(method, url, headers, json_body, params):
        captured.update({"method": method, "url": url, "body": json_body})
        return 200, json.dumps({"name": "f.txt"})

    HttpRecorder(responder, monkeypatch)
    payload = base64.b64encode(b"hello bytes").decode()
    await client().upload(payload, "content/f.txt")
    assert captured["method"] == "PUT"
    assert captured["url"] == f"{BASE}/api/contents/content/f.txt"
    assert captured["body"] == {"name": "f.txt", "path": "content/f.txt", "type": "file",
                                "format": "base64", "content": payload, "chunk": 1}


async def test_download_decodes_base64(monkeypatch):
    def responder(method, url, headers, json_body, params):
        assert params.get("content") == "1"
        return 200, json.dumps({"type": "file", "format": "base64",
                                "content": base64.b64encode(b"\x00\x01binary").decode()})

    HttpRecorder(responder, monkeypatch)
    data = await client().download("content/blob.bin")
    assert data == b"\x00\x01binary"


async def test_download_rejects_directory(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return 200, json.dumps({"type": "directory", "format": "json", "content": {}})

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(contents_mod.ContentsError) as exc_info:
        await client().download("content")
    assert exc_info.value.status == 400


async def test_404_maps_to_not_found(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return 404, "not found"

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(contents_mod.ContentsNotFoundError):
        await client().list_dir("content/missing")


async def test_error_messages_never_leak_token_or_url(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return 500, "internal"

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(contents_mod.ContentsError) as exc_info:
        await client().rm("content/secret.txt")
    message = str(exc_info.value)
    assert TOKEN not in message
    assert BASE not in message
    assert "colab-runtime-proxy-token" not in message


async def test_transport_error_sanitized(monkeypatch):
    from colabapi import net as net_mod

    async def boom(method, url, **kwargs):
        raise net_mod.HttpError("connection reset to https://proxy.example.test with token=secret")

    monkeypatch.setattr(net, "http_request", boom)
    with pytest.raises(contents_mod.ContentsError) as exc_info:
        await client().list_dir("content")
    message = str(exc_info.value)
    assert "secret" not in message
    assert TOKEN not in message