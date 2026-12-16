import json

import pytest
from urllib.parse import urlparse, parse_qs

from colabapi import google_auth
from conftest import HttpRecorder


async def test_build_auth_url():
    url, verifier = google_auth.build_auth_url("state123")
    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert qs["client_id"] == [google_auth.CLIENT_ID]
    assert qs["redirect_uri"] == [google_auth.REDIRECT_URI]
    assert qs["response_type"] == ["code"]
    assert qs["access_type"] == ["offline"]
    assert qs["prompt"] == ["consent"]
    assert qs["state"] == ["state123"]
    scopes = qs["scope"][0].split()
    assert "https://www.googleapis.com/auth/colaboratory" in scopes
    assert "https://www.googleapis.com/auth/userinfo.email" in scopes
    assert "https://www.googleapis.com/auth/drive.file" in scopes
    # PKCE is required by Google for this client (see google_auth.build_auth_url docstring)
    assert qs["code_challenge_method"] == ["S256"]
    assert len(qs["code_challenge"][0]) == 43
    assert qs["code_challenge"][0] == google_auth.code_challenge_from(verifier)
    assert 43 <= len(verifier) <= 128


async def test_exchange_code_posts_authorization_code_grant(monkeypatch):
    captured = {}

    def responder(method, url, headers, json_body, params):
        captured.update({"method": method, "url": url, "body": json_body})
        return 200, json.dumps({"access_token": "at", "expires_in": 3599,
                                "refresh_token": "rt", "scope": "openid"})

    HttpRecorder(responder, monkeypatch)
    result = await google_auth.exchange_code("the-code", "verifier-abc")
    assert result["access_token"] == "at"
    assert captured["method"] == "POST"
    assert captured["url"] == google_auth.TOKEN_URL
    assert captured["body"]["grant_type"] == "authorization_code"
    assert captured["body"]["code"] == "the-code"
    assert captured["body"]["code_verifier"] == "verifier-abc"
    assert captured["body"]["redirect_uri"] == google_auth.REDIRECT_URI
    assert captured["body"]["client_id"] == google_auth.CLIENT_ID


async def test_exchange_code_error_is_safe(monkeypatch):
    secret_code = "super-secret-code-value"

    def responder(method, url, headers, json_body, params):
        return 400, json.dumps({"error": "invalid_grant", "error_description": "Code expired."})

    HttpRecorder(responder, monkeypatch)
    with pytest.raises(google_auth.AuthError) as exc_info:
        await google_auth.exchange_code(secret_code, "verifier")
    message = str(exc_info.value)
    assert "Code expired." in message
    assert secret_code not in message


async def test_refresh_requires_refresh_token():
    with pytest.raises(google_auth.AuthError):
        await google_auth.refresh("")


async def test_refresh_posts_refresh_grant(monkeypatch):
    captured = {}

    def responder(method, url, headers, json_body, params):
        captured.update(json_body)
        return 200, json.dumps({"access_token": "at2", "expires_in": 3599})

    HttpRecorder(responder, monkeypatch)
    result = await google_auth.refresh("rt-1")
    assert result["access_token"] == "at2"
    assert captured["grant_type"] == "refresh_token"
    assert captured["refresh_token"] == "rt-1"


async def test_tokeninfo(monkeypatch):
    def responder(method, url, headers, json_body, params):
        assert params["access_token"] == "tok"
        return 200, json.dumps({"email": "a@b.c", "scope": "openid email"})

    HttpRecorder(responder, monkeypatch)
    info = await google_auth.tokeninfo("tok")
    assert info["email"] == "a@b.c"