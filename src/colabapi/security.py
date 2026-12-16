"""Authentication dependency: two credential classes, one X-API-Key header.

- ``gca_…`` API keys    -> D1  (permanent accounts; password required — user
  mandate 2026-12-16: only account holders get usable API keys).
- ``gcs_…`` site tokens -> KV  (site-only identities; HARD 1-hour expiry on
  everything, active sessions included).

Google credentials auto-refresh within 5 minutes of expiry. The refresh write
goes to D1 (accounts) or KV (site-only, re-put with the REMAINING ttl so the
1-hour anchor never slides). When a refresh response omits refresh_token
(Google only sends it on first issuance), the stored one is preserved.
"""

import time
from dataclasses import dataclass

from fastapi import Header, HTTPException

from . import accounts, google_auth, store

REFRESH_MARGIN_SECONDS = 300


@dataclass
class UserContext:
    kv: object
    db: object | None
    user_id: str
    email: str
    api_key: str
    access_token: str
    account_type: str          # "password" | "site-only"
    expires_at: float | None   # site-only hard expiry; None = permanent


async def _refresh_d1(db, user_id: str, creds: dict, email: str) -> str:
    """Return a fresh access token, refreshing (and persisting) if needed."""
    if creds["expires_at"] - time.time() >= REFRESH_MARGIN_SECONDS or not creds.get("refresh_token"):
        return creds["access_token"]
    try:
        token_response = await google_auth.refresh(creds["refresh_token"])
    except google_auth.AuthError:
        return creds["access_token"]  # truly dead creds surface a clean 401 downstream
    await accounts.save_creds(db, user_id, accounts.creds_from_token_response(token_response), email)
    return token_response["access_token"]


async def _refresh_kv(kv, user: UserContext, creds: dict) -> str:
    if creds["expires_at"] - time.time() >= REFRESH_MARGIN_SECONDS or not creds.get("refresh_token"):
        return creds["access_token"]
    try:
        token_response = await google_auth.refresh(creds["refresh_token"])
    except google_auth.AuthError:
        return creds["access_token"]
    await store.save_google_creds(kv, user.user_id, token_response,
                                  ttl=store.remaining_ttl(user))
    return token_response["access_token"]


async def current_user(x_api_key: str | None = Header(default=None)) -> UserContext:
    """FastAPI dependency: resolve X-API-Key (gca_ -> D1, gcs_ -> KV) or 401."""
    if not x_api_key:
        raise HTTPException(status_code=401, detail="Missing X-API-Key header. Get one via POST /auth/token.")
    kv = store.get_kv()

    if x_api_key.startswith(store.API_KEY_PREFIX):
        db = accounts.get_db()
        key_row = await accounts.load_key_row(db, x_api_key)
        if key_row is None:
            raise HTTPException(status_code=401, detail="Invalid or revoked API key.")
        if key_row.get("expires_at") and key_row["expires_at"] < time.time():
            raise HTTPException(status_code=401, detail="This API key has expired.")
        account = await accounts.load_account(db, key_row["user_id"])
        if account is None:
            raise HTTPException(status_code=401, detail="Account no longer exists.")
        creds = await accounts.load_creds(db, account["user_id"])
        if creds is None:
            raise HTTPException(status_code=401,
                                detail="No Google credentials stored; log in again via /auth/token.")
        access_token = await _refresh_d1(db, account["user_id"], creds, account["email"])
        await accounts.touch_key_last_used(db, key_row["id"])
        return UserContext(kv=kv, db=db, user_id=account["user_id"],
                           email=account["email"], api_key=x_api_key,
                           access_token=access_token, account_type="password",
                           expires_at=None)

    if x_api_key.startswith(store.SITE_TOKEN_PREFIX):
        token = await store.load_site_token(kv, x_api_key)
        if token is None:
            raise HTTPException(status_code=401, detail="Invalid or expired site token.")
        meta = await store.load_user_meta(kv, token["user_id"])
        if meta is None or (meta.get("expires_at") or 0) < time.time():
            raise HTTPException(status_code=401,
                                detail="Site-only account expired (1 hour). Sign in again via /auth/token.")
        creds = await store.load_google_creds(kv, token["user_id"])
        if creds is None:
            raise HTTPException(status_code=401,
                                detail="Google credentials expired (1 hour). Sign in again via /auth/token.")
        user = UserContext(kv=kv, db=None, user_id=token["user_id"],
                           email=meta.get("email", ""), api_key=x_api_key,
                           access_token="", account_type="site-only",
                           expires_at=meta.get("expires_at"))
        user.access_token = await _refresh_kv(kv, user, creds)
        return user

    raise HTTPException(status_code=401, detail="Invalid or revoked API key.")
