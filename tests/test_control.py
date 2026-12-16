import json
import uuid

import pytest

from colabapi import control, net
from conftest import HttpRecorder

TOKEN = "google-access-token"


def resp(obj, status=200, xssi=True):
    body = json.dumps(obj)
    if xssi:
        body = net.XSSI_PREFIX + body
    return status, body


async def test_notebook_hash_format():
    value = control.notebook_hash(uuid.UUID("12345678-1234-5678-1234-567812345678"))
    assert len(value) == 44
    assert "_" in value
    assert "-" not in value
    assert value.endswith("." * 8)
    assert value.startswith("12345678_1234_5678_1234_567812345678")


async def test_assign_returns_existing_assignment_without_post(monkeypatch):
    existing = {"endpoint": "m-s-1", "runtimeProxyInfo": {"token": "t", "url": "u", "tokenExpiresInSeconds": 3600}}
    methods = []

    def responder(method, url, headers, json_body, params):
        methods.append(method)
        assert params["nbh"] and len(params["nbh"]) == 44
        assert params["authuser"] == "0"
        assert headers["Authorization"] == f"Bearer {TOKEN}"
        return resp(existing)

    HttpRecorder(responder, monkeypatch)
    result = await control.assign(TOKEN, "cpu")
    assert result == existing
    assert methods == ["GET"]


async def test_assign_get_then_post_xsrf(monkeypatch):
    calls_seen = []

    def responder(method, url, headers, json_body, params):
        calls_seen.append((method, url, dict(headers), dict(params or {})))
        if method == "GET":
            return resp({"acc": "T4", "nbh": params["nbh"], "token": "xsrf-123", "variant": "GPU"})
        return resp({"endpoint": "m-s-2", "runtimeProxyInfo": {"token": "t2", "url": "u2", "tokenExpiresInSeconds": 3600}})

    HttpRecorder(responder, monkeypatch)
    monkeypatch.setattr(control, "ASSIGN_BACKOFF_SECONDS", 0.0)
    result = await control.assign(TOKEN, "t4")

    assert result["endpoint"] == "m-s-2"
    assert [c[0] for c in calls_seen] == ["GET", "POST"]
    assert calls_seen[1][2]["X-Goog-Colab-Token"] == "xsrf-123"
    assert calls_seen[0][3]["variant"] == "GPU"
    assert calls_seen[0][3]["accelerator"] == "T4"


async def test_assign_412_raises_quota(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return resp({"error": "too many"}, status=412)

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(control.QuotaError) as exc_info:
        await control.assign(TOKEN, "cpu")
    assert exc_info.value.status == 429


async def test_assign_retries_503_then_reconciles(monkeypatch):
    attempts = {"n": 0}
    existing = {"endpoint": "m-s-3", "runtimeProxyInfo": {"token": "t", "url": "u", "tokenExpiresInSeconds": 3600}}

    def responder(method, url, headers, json_body, params):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return resp({"error": "bad gateway"}, status=503)
        return resp(existing)

    HttpRecorder(responder, monkeypatch)
    monkeypatch.setattr(control, "ASSIGN_BACKOFF_SECONDS", 0.0)
    result = await control.assign(TOKEN, "cpu")
    assert result == existing
    assert attempts["n"] == 2


async def test_assign_rejects_unknown_hardware(monkeypatch):
    HttpRecorder(lambda *a: resp({}), monkeypatch)
    with pytest.raises(control.ApiError) as exc_info:
        await control.assign(TOKEN, "h100")
    assert exc_info.value.status == 422


async def test_assign_401_maps_to_auth_hint(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return resp({"error": "unauthorized"}, status=401)

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(control.ApiError) as exc_info:
        await control.assign(TOKEN, "cpu")
    assert exc_info.value.status == 401
    assert "colaboratory" in exc_info.value.message


async def test_unassign_get_then_post(monkeypatch):
    calls = []

    def responder(method, url, headers, json_body, params):
        calls.append((method, url, dict(headers)))
        return resp({"token": "xsrf-u"})

    HttpRecorder(responder, monkeypatch)
    await control.unassign(TOKEN, "m-s-9")
    assert [c[0] for c in calls] == ["GET", "POST"]
    assert calls[1][2]["X-Goog-Colab-Token"] == "xsrf-u"
    assert "/tun/m/unassign/m-s-9" in calls[0][1]


async def test_list_assignments_parses_xssi(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return resp({"assignments": [{"endpoint": "m-s-1"}]})

    HttpRecorder(responder, monkeypatch)
    result = await control.list_assignments(TOKEN)
    assert result == [{"endpoint": "m-s-1"}]


async def test_ccu_info_maps_fields(monkeypatch):
    def responder(method, url, headers, json_body, params):
        return resp({"currentBalance": 12.5, "consumptionRateHourly": 0.5, "assignmentsCount": 2})

    HttpRecorder(responder, monkeypatch)
    result = await control.ccu_info(TOKEN)
    assert result == {"current_balance": 12.5, "consumption_rate_hourly": 0.5, "assignments_count": 2}


async def test_drive_flow_propagates_on_success(monkeypatch):
    calls = []

    def responder(method, url, headers, json_body, params, body=None):
        calls.append({"method": method, "url": url, "headers": dict(headers),
                      "params": dict(params or {}), "body": body})
        if method == "GET":
            return resp({"token": "xsrf-d"})
        return resp({"success": True})

    HttpRecorder(responder, monkeypatch)
    result = await control.drive_credentials_flow(TOKEN, "m-s-9")
    assert result == ("propagated", None)
    assert [c["method"] for c in calls] == ["GET", "POST", "POST"]
    assert calls[0]["url"].endswith("/tun/m/credentials-propagation/m-s-9")
    assert calls[0]["params"]["authtype"] == "dfs_ephemeral"
    assert calls[0]["params"]["authuser"] == "0"
    assert calls[1]["headers"]["X-Goog-Colab-Token"] == "xsrf-d"
    assert "multipart/form-data" in calls[1]["headers"]["Content-Type"]
    # exact requests-compatible shape: plain text field, no filename param
    assert 'Content-Disposition: form-data; name="file_id"\r\n\r\nempty.ipynb\r\n' in calls[1]["body"]
    assert "filename=" not in calls[1]["body"]
    assert calls[1]["params"]["dryrun"] == "true"
    assert calls[2]["params"]["dryrun"] == "false"
    # authuser=0 must ride on the POSTs too (live 400 without it)
    assert calls[1]["params"]["authuser"] == "0"
    assert calls[2]["params"]["authuser"] == "0"


async def test_drive_flow_needs_consent(monkeypatch):
    """Dryrun AND real POST both report the consent URI → needs_consent."""
    posts = []

    def responder(method, url, headers, json_body, params, body=None):
        if method == "GET":
            return resp({"token": "xsrf-d"})
        posts.append((params or {}).get("dryrun"))
        return resp({"success": False, "unauthorized_redirect_uri": "https://drive.test/consent"})

    HttpRecorder(responder, monkeypatch)
    result = await control.drive_credentials_flow(TOKEN, "m-s-9")
    assert result == ("needs_consent", "https://drive.test/consent")
    # CLI-faithful: the real POST is attempted even when the dryrun wants consent
    assert posts == ["true", "false"]


async def test_drive_flow_real_post_after_consent_wins(monkeypatch):
    """The two-call case: dryrun still says 'needs consent' (fresh state token),
    but the real POST finds the account-level grant → propagated."""
    def responder(method, url, headers, json_body, params, body=None):
        if method == "GET":
            return resp({"token": "xsrf-d"})
        if (params or {}).get("dryrun") == "true":
            return resp({"success": False, "unauthorized_redirect_uri": "https://drive.test/consent"})
        return resp({"success": True})

    HttpRecorder(responder, monkeypatch)
    result = await control.drive_credentials_flow(TOKEN, "m-s-9")
    assert result == ("propagated", None)


async def test_drive_flow_dryrun_failure_raises(monkeypatch):
    def responder(method, url, headers, json_body, params, body=None):
        if method == "GET":
            return resp({"token": "xsrf-d"})
        return resp({"error": "boom"}, status=500)

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(control.ApiError) as exc_info:
        await control.drive_credentials_flow(TOKEN, "m-s-9")
    assert exc_info.value.status == 502


async def test_keep_alive_sends_tunnel_header(monkeypatch):
    calls = []

    def responder(method, url, headers, json_body, params):
        calls.append((method, url, dict(headers)))
        return resp({})

    HttpRecorder(responder, monkeypatch)
    ok = await control.keep_alive(TOKEN, "m-s-9")
    assert ok is True
    assert calls[0][0] == "GET"
    assert calls[0][1].endswith("/tun/m/m-s-9/keep-alive/")
    assert calls[0][2]["X-Colab-Tunnel"] == "Google"