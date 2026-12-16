"""KV persistence: primitives, API keys, Google credentials, session records.

All functions take the KV namespace as their first argument so unit tests can
pass a fake; production code obtains it via ``get_kv()``.
"""

import json
import secrets
import time
import uuid

API_KEY_PREFIX = "gca_"
PENDING_STATE_TTL = 600


def get_kv():
    """Return the bound COLAB_KV namespace (lazy import: workers-only)."""
    from workers import env

    return env.COLAB_KV


async def kv_get(kv, key: str):
    raw = await kv.get(key)
    if raw is None or raw == "":
        return None
    return json.loads(raw)


async def kv_put(kv, key: str, value: object, ttl: int | None = None):
    payload = json.dumps(value)
    if ttl is not None:
        await kv.put(key, payload, expirationTtl=ttl)
    else:
        await kv.put(key, payload)


async def kv_delete(kv, key: str):
    await kv.delete(key)


def new_api_key() -> str:
    return API_KEY_PREFIX + secrets.token_urlsafe(24)


def new_user_id() -> str:
    return uuid.uuid4().hex


async def create_api_key(kv, user_id: str, email: str) -> str:
    api_key = new_api_key()
    await kv_put(kv, f"apikey:{api_key}", {"user_id": user_id, "email": email, "created": time.time()})
    return api_key


async def get_api_key_record(kv, api_key: str):
    return await kv_get(kv, f"apikey:{api_key}")


async def delete_api_key(kv, api_key: str):
    await kv_delete(kv, f"apikey:{api_key}")


async def save_google_creds(kv, user_id: str, token_response: dict, ttl: int | None = None):
    """Store an OAuth token response (access_token/expires_in/refresh_token/scope).

    ``ttl`` gives the record a KV expiry (site-only accounts: the whole account
    must die at the 1-hour mark). When the response omits refresh_token (Google
    only sends it on first issuance), the existing stored refresh_token is
    PRESERVED — otherwise the first auto-refresh would destroy it.
    """
    refresh_token = token_response.get("refresh_token")
    if not refresh_token:
        existing = await load_google_creds(kv, user_id)
        refresh_token = (existing or {}).get("refresh_token")
    record = {
        "access_token": token_response["access_token"],
        "expires_at": time.time() + int(token_response.get("expires_in", 3600)),
        "refresh_token": refresh_token,
        "scope": token_response.get("scope", ""),
    }
    await kv_put(kv, f"user:{user_id}:google", record, ttl=ttl)
    return record


async def load_google_creds(kv, user_id: str):
    return await kv_get(kv, f"user:{user_id}:google")


async def delete_google_creds(kv, user_id: str):
    await kv_delete(kv, f"user:{user_id}:google")


async def load_sessions(kv, user_id: str) -> dict:
    return (await kv_get(kv, f"user:{user_id}:sessions")) or {}


async def save_sessions(kv, user_id: str, sessions: dict, ttl: int | None = None):
    await kv_put(kv, f"user:{user_id}:sessions", sessions, ttl=ttl)


async def put_pending_state(kv, state: str, code_verifier: str):
    await kv_put(kv, f"pending:{state}",
                 {"created": time.time(), "code_verifier": code_verifier},
                 ttl=PENDING_STATE_TTL)


async def consume_pending_state(kv, state: str):
    """Single-use: returns the record (with code_verifier) or None when invalid."""
    key = f"pending:{state}"
    record = await kv_get(kv, key)
    if record is None:
        return None
    await kv_delete(kv, key)
    return record


AUTH_FLOW_TTL = 900


def auth_key(user_id: str, name: str) -> str:
    return f"user:{user_id}:auth:{name}"


async def save_auth_flow(kv, user_id: str, name: str, record: dict):
    """Pending VM-auth flow record (consent URL + optional code) that the
    blocked POST /auth request polls (HANDOFF §7 design A)."""
    await kv_put(kv, auth_key(user_id, name), record, ttl=AUTH_FLOW_TTL)


async def load_auth_flow(kv, user_id: str, name: str):
    return await kv_get(kv, auth_key(user_id, name))


async def delete_auth_flow(kv, user_id: str, name: str):
    await kv_delete(kv, auth_key(user_id, name))


async def purge_user(kv, user_id: str) -> int:
    """Delete every ``user:{user_id}:*`` key (creds, sessions, history, auth
    flows) so logout leaves no residue behind a revoked key. Returns the count
    of deleted keys.

    KV listing is eventually consistent; a stale key under a dead user prefix
    is unreachable residue, not a security hole (the API key mapping is gone).
    Handles both KV ``list`` shapes (object with ``keys``/``cursor`` or a bare
    array of ``{name}`` entries) and paginates defensively.
    """
    prefix = f"user:{user_id}:"
    deleted = 0
    cursor = None
    while True:
        listing = await kv.list(prefix=prefix) if cursor is None \
            else await kv.list(prefix=prefix, cursor=cursor)
        if isinstance(listing, dict):
            items = listing.get("keys") or []
            complete = bool(listing.get("list_complete", True))
            cursor = listing.get("cursor") or None
        else:
            items = list(listing or [])
            complete = bool(getattr(listing, "list_complete", True))
            cursor = getattr(listing, "cursor", None)
        for item in items:
            name = item.get("name") if isinstance(item, dict) else item
            if name:
                await kv.delete(name)
                deleted += 1
        if complete or not items or not cursor:
            break
    return deleted


# --- Site tokens + site-only account metadata (Phase 3) -----------------------

SITE_TOKEN_PREFIX = "gcs_"
# Site-only accounts (no password) live EXACTLY one hour, including active
# sessions — user-mandated (2026-12-16). The expiry is anchored at creation;
# every re-put computes the REMAINING ttl from ``expires_at`` so the anchor
# never slides.
SITE_ONLY_TTL_SECONDS = 3600


def new_site_token() -> str:
    return SITE_TOKEN_PREFIX + secrets.token_urlsafe(24)


async def create_site_token(kv, user_id: str, expires_at: float) -> str:
    token = new_site_token()
    ttl = max(1, int(expires_at - time.time()))
    await kv_put(kv, f"sitetoken:{token}",
                 {"user_id": user_id, "expires_at": expires_at}, ttl=ttl)
    return token


async def load_site_token(kv, token: str):
    return await kv_get(kv, f"sitetoken:{token}")


async def delete_site_token(kv, token: str):
    await kv_delete(kv, f"sitetoken:{token}")


async def save_user_meta(kv, user_id: str, meta: dict, ttl: int | None = None):
    await kv_put(kv, f"user:{user_id}:meta", meta, ttl=ttl)


async def load_user_meta(kv, user_id: str):
    return await kv_get(kv, f"user:{user_id}:meta")


async def delete_user_meta(kv, user_id: str):
    await kv_delete(kv, f"user:{user_id}:meta")


def remaining_ttl(user) -> int | None:
    """KV ttl for a site-only user's writes (None = persistent account)."""
    expires_at = getattr(user, "expires_at", None)
    if expires_at is None:
        return None
    return max(1, int(expires_at - time.time()))