"""D1-backed account storage: accounts, Google credentials, API keys.

Layout decisions (2026-12-16, user-directed):
- Google credentials are stored RAW (no encoding/encryption layer) and are
  never logged or journaled.
- Password material: the browser derives the secret (PBKDF2-HMAC-SHA256,
  600k iterations, Web Crypto); the server stores the KDF salt plus
  HMAC-SHA256(pepper, derived) only. A D1 leak therefore grants nothing
  usable: the derived value is never stored and the pepper never leaves the
  server.
- API keys (``gca_…``) are stored as SHA-256 hashes (keys are 192-bit random,
  so a plain hash suffices); plaintext is shown exactly once at creation.

All functions take the D1 database as their first argument (same seam
discipline as ``store.py``): production passes ``get_db()``; tests monkeypatch
these functions or the ``get_db`` accessor.
"""

import hashlib
import hmac
import time
import uuid

from . import pepper as pepper_mod

KDF_ITERATIONS = 600_000

_SELECT_ACCOUNT = (
    "SELECT user_id, email, pw_salt, pw_hash, kdf_iters, created_at, last_login_at "
    "FROM accounts WHERE {where}"
)
_SELECT_CREDS = (
    "SELECT user_id, access_token, refresh_token, expires_at, scope, token_type, email, updated_at "
    "FROM google_creds WHERE user_id = ?"
)
_SELECT_KEY_COLS = "id, key_hash, key_prefix, user_id, label, expires_at, created_at, last_used_at"


def get_db():
    """Return the bound D1 database (lazy import: workers-only)."""
    from workers import env

    return env.DB


def new_user_id() -> str:
    return uuid.uuid4().hex


def hash_key(api_key: str) -> str:
    """SHA-256 of the full API key — the D1 lookup key (never store plaintext)."""
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


def key_prefix(api_key: str) -> str:
    """Display-safe fragment: ``gca_ab12…`` (first 10 chars)."""
    return api_key[:10]


def pw_hmac(derived: str) -> str:
    """HMAC-SHA256(pepper, client-derived value) — what D1 stores for a password."""
    return hmac.new(pepper_mod.get_pepper(), derived.encode("utf-8"),
                    hashlib.sha256).hexdigest()


def verify_pw(stored_hash: str, derived: str) -> bool:
    return hmac.compare_digest(stored_hash, pw_hmac(derived))


def creds_from_token_response(token_response: dict) -> dict:
    """OAuth token response -> google_creds row shape (values stored raw)."""
    return {
        "access_token": token_response["access_token"],
        "refresh_token": token_response.get("refresh_token"),
        "expires_at": time.time() + int(token_response.get("expires_in", 3600)),
        "scope": token_response.get("scope", ""),
        "token_type": token_response.get("token_type", "Bearer"),
    }


def _rows(result) -> list[dict]:
    """Normalize a D1 ``.all()`` result (dict or JS-object interop shapes)."""
    if not result:
        return []
    results = result.get("results") if isinstance(result, dict) else getattr(result, "results", None)
    return list(results or [])


# --- accounts ---------------------------------------------------------------

async def load_account_by_email(db, email: str):
    result = await db.prepare(_SELECT_ACCOUNT.format(where="email = ?")).bind(email).all()
    rows = _rows(result)
    return rows[0] if rows else None


async def load_account(db, user_id: str):
    result = await db.prepare(_SELECT_ACCOUNT.format(where="user_id = ?")).bind(user_id).all()
    rows = _rows(result)
    return rows[0] if rows else None


async def create_account(db, user_id: str, email: str, pw_salt: str, pw_hash: str,
                         iterations: int = KDF_ITERATIONS):
    await db.prepare(
        "INSERT INTO accounts (user_id, email, pw_salt, pw_hash, kdf_iters, created_at, last_login_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)"
    ).bind(user_id, email, pw_salt, pw_hash, iterations, time.time(), None).run()


async def update_last_login(db, user_id: str):
    await db.prepare("UPDATE accounts SET last_login_at = ? WHERE user_id = ?") \
        .bind(time.time(), user_id).run()


# --- google credentials ------------------------------------------------------

async def load_creds(db, user_id: str):
    result = await db.prepare(_SELECT_CREDS).bind(user_id).all()
    rows = _rows(result)
    return rows[0] if rows else None


async def save_creds(db, user_id: str, creds: dict, email: str = ""):
    """Upsert credentials. When the token response omits refresh_token (Google
    only sends it on first issuance), the existing stored refresh_token is
    PRESERVED — otherwise the first auto-refresh would destroy it."""
    refresh_token = creds.get("refresh_token")
    if not refresh_token:
        existing = await load_creds(db, user_id)
        refresh_token = (existing or {}).get("refresh_token")
    await db.prepare(
        "INSERT INTO google_creds (user_id, access_token, refresh_token, expires_at, scope, token_type, email, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(user_id) DO UPDATE SET access_token = excluded.access_token, "
        "refresh_token = excluded.refresh_token, expires_at = excluded.expires_at, "
        "scope = excluded.scope, token_type = excluded.token_type, email = excluded.email, "
        "updated_at = excluded.updated_at"
    ).bind(user_id, creds["access_token"], refresh_token, creds["expires_at"],
           creds.get("scope", ""), creds.get("token_type", "Bearer"), email,
           time.time()).run()


# --- API keys -----------------------------------------------------------------

async def create_key_row(db, user_id: str, api_key: str, label: str = "default",
                         expires_at: float | None = None) -> int:
    result = await db.prepare(
        "INSERT INTO api_keys (key_hash, key_prefix, user_id, label, expires_at, created_at, last_used_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)"
    ).bind(hash_key(api_key), key_prefix(api_key), user_id, label, expires_at,
           time.time(), None).run()
    meta = result.get("meta") if isinstance(result, dict) else getattr(result, "meta", None)
    return int((meta or {}).get("last_row_id", 0))


async def load_key_row(db, api_key: str):
    result = await db.prepare(
        f"SELECT {_SELECT_KEY_COLS} FROM api_keys WHERE key_hash = ?"
    ).bind(hash_key(api_key)).all()
    rows = _rows(result)
    return rows[0] if rows else None


async def load_key_by_id(db, key_id: int, user_id: str):
    """Ownership-scoped lookup (a user can only touch their own keys)."""
    result = await db.prepare(
        f"SELECT {_SELECT_KEY_COLS} FROM api_keys WHERE id = ? AND user_id = ?"
    ).bind(key_id, user_id).all()
    rows = _rows(result)
    return rows[0] if rows else None


async def list_keys(db, user_id: str) -> list[dict]:
    result = await db.prepare(
        f"SELECT {_SELECT_KEY_COLS} FROM api_keys WHERE user_id = ? ORDER BY created_at"
    ).bind(user_id).all()
    return _rows(result)


async def delete_key_row(db, key_id: int):
    await db.prepare("DELETE FROM api_keys WHERE id = ?").bind(key_id).run()


async def touch_key_last_used(db, key_id: int):
    await db.prepare("UPDATE api_keys SET last_used_at = ? WHERE id = ?") \
        .bind(time.time(), key_id).run()


# --- destructive ---------------------------------------------------------------

async def delete_user_data(db, user_id: str):
    """Full account destruction: keys, credentials, account row."""
    await db.prepare("DELETE FROM api_keys WHERE user_id = ?").bind(user_id).run()
    await db.prepare("DELETE FROM google_creds WHERE user_id = ?").bind(user_id).run()
    await db.prepare("DELETE FROM accounts WHERE user_id = ?").bind(user_id).run()
