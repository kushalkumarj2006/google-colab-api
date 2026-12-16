"""Shared test doubles: FakeKV, scripted HTTP, seeded user context."""

import json
import time

import pytest

from colabapi import store


class FakeKV:
    """In-memory KV namespace mimicking the Workers KV string API."""

    def __init__(self):
        self.data: dict[str, str] = {}
        self._deadlines: dict[str, float] = {}

    async def get(self, key):
        deadline = self._deadlines.get(key)
        if deadline is not None and deadline < time.time():
            self.data.pop(key, None)
            self._deadlines.pop(key, None)
            return None
        return self.data.get(key)

    async def put(self, key, value, expirationTtl=None):
        self.data[key] = value
        if expirationTtl is not None:
            self._deadlines[key] = time.time() + expirationTtl

    async def delete(self, key):
        self.data.pop(key, None)
        self._deadlines.pop(key, None)

    async def list(self, prefix=None, cursor=None, limit=None):
        names = sorted(k for k in self.data if prefix is None or k.startswith(prefix))
        return {"keys": [{"name": n} for n in names], "list_complete": True, "cursor": None}


@pytest.fixture
def kv(monkeypatch):
    fake = FakeKV()
    monkeypatch.setattr(store, "get_kv", lambda: fake)
    return fake


class HttpRecorder:
    """Scripted replacement for net.http_request.

    ``responder(method, url, headers, json_body, params) -> (status, text)``.
    Every call is appended to ``calls`` for assertions.
    """

    def __init__(self, responder, monkeypatch):
        from colabapi import net

        self.calls: list[dict] = []

        async def http_request(method, url, *, headers=None, json_body=None, params=None, body=None):
            self.calls.append({"method": method, "url": url, "headers": headers or {},
                               "json_body": json_body, "params": params, "body": body})
            if body is None:
                return responder(method, url, headers, json_body, params)
            return responder(method, url, headers, json_body, params, body)

        monkeypatch.setattr(net, "http_request", http_request)


def seed_user(kv: FakeKV, user_id: str = "user1", email: str = "test@example.com",
              site_token: str = "gcs_testkey", expires_in: int = 3600,
              account_expires_in: int = 86400):
    """Seed a SITE-ONLY identity (the Phase-3 default test principal): site
    token + user meta + Google creds. ``account_expires_in`` is the 1-hour
    account anchor (tests use a far-future value so remaining_ttl never
    clips); ``expires_in`` is the Google access-token lifetime. Returns the
    site token (send it as X-API-Key)."""
    now = time.time()
    kv.data[f"sitetoken:{site_token}"] = json.dumps(
        {"user_id": user_id, "expires_at": now + account_expires_in})
    kv.data[f"user:{user_id}:meta"] = json.dumps({
        "type": "site-only", "email": email,
        "created_at": now, "expires_at": now + account_expires_in})
    kv.data[f"user:{user_id}:google"] = json.dumps({
        "access_token": "google-access-token",
        "expires_at": now + expires_in,
        "refresh_token": "google-refresh-token",
        "scope": "openid",
    })
    return site_token


def seed_session(kv: FakeKV, user_id: str = "user1", name: str = "sess1",
                 endpoint: str = "m-s-test", expires_in: int = 3600,
                 kernel_id=None, session_id=None):
    """Seed a session record with a non-expiring proxy token."""
    record = {
        "name": name,
        "hardware": "cpu",
        "endpoint": endpoint,
        "url": "https://proxy.example.test",
        "token": "proxy-token-secret",
        "token_expires_at": time.time() + expires_in,
        "kernel_id": kernel_id,
        "session_id": session_id,
        "created_at": time.time(),
    }
    key = f"user:{user_id}:sessions"
    sessions = json.loads(kv.data.get(key, "{}"))
    sessions[name] = record
    kv.data[key] = json.dumps(sessions)
    return record