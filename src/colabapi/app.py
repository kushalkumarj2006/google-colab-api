"""FastAPI application: routes + error mapping.

create_app() is pure FastAPI (no workers imports at module level) so unit tests
can build the app on CPython; src/main.py adds the Workers ASGI entrypoint.
"""

import asyncio
import base64
import json
import mimetypes
import os
import re
import secrets
import time

from fastapi import Depends, FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response, StreamingResponse
from starlette.exceptions import HTTPException

from . import accounts, contents as contents_mod
from . import control, google_auth, history as history_mod
from . import kernel as kernel_mod, security, sessions, store
from .models import (
    AuthCompleteRequest,
    AuthTokenRequest,
    AutomationRunRequest,
    CreateKeyRequest,
    CreateSessionRequest,
    DeleteAccountRequest,
    DriveMountRequest,
    ExecRequest,
    ExecuteNotebookRequest,
    InstallRequest,
    LoginPrepRequest,
    LoginRequest,
    PasswordSetupRequest,
    RecoverRequest,
    UploadRequest,
)

DEFAULT_TIMEOUT = 30.0
INSTALL_TIMEOUT = 300.0
DRIVE_MOUNT_TIMEOUT = 600.0
# Ceiling for the streaming raw-body upload endpoint (defensive: the whole file
# is buffered base64-encoded in the Worker before the Contents-API PUT).
MAX_STREAM_UPLOAD_BYTES = 50 * 1024 * 1024
# vm-auth blocked-request polling (design A, HANDOFF §7): the hook's poll
# window stays inside the exec idle timeout so a deadline answers "" (clean
# gcloud failure) instead of tripping KernelTimeout. 600s = CLI parity
# (INTERACTIVE_AUTOMATION_TIMEOUT_SEC).
AUTH_FLOW_TIMEOUT = 600.0
AUTH_POLL_SECONDS = 540.0
AUTH_POLL_INTERVAL = 2.0
FILES_DEFAULT_PATH = "content"
# The VM-side auth flow prints an OAuth URL of this shape to stdout; captured
# from stream outputs to round-trip to the client (phase2-reference.md §4).
AUTH_URL_PATTERN = re.compile(r"""https://accounts\.google\.com/o/oauth2/(?:v2/)?auth[^\s"'`<>]+""")
# CLI-equivalent warm-up run before every exec (mirrors the Colab CLI): sets the
# working directory to /content and suppresses IPython's "To exit: use 'exit',
# 'quit', or Ctrl-D" warning that pollutes stderr on sys.exit() runs.
WARMUP_CODE = (
    "import os, warnings\n"
    "warnings.filterwarnings('ignore', message='To exit: use')\n"
    "os.makedirs('/content', exist_ok=True)\n"
    "os.chdir('/content')"
)


def _session_view(record: dict) -> dict:
    """Public shape of a session record: never includes the proxy token."""
    return {
        "name": record["name"],
        "hardware": record["hardware"],
        "endpoint": record.get("endpoint"),
        "created_at": record.get("created_at"),
        "kernel_active": bool(record.get("kernel_id")),
    }


def _env_prelude(env: dict[str, str]) -> str:
    """``os.environ`` assignments (repr-escaped) run before the user's code."""
    lines = ["import os"]
    for key, value in env.items():
        lines.append(f"os.environ[{key!r}] = {value!r}")
    return "\n".join(lines)


async def _journal(user: security.UserContext, name: str, event_type: str, **data):
    """History journaling with the account-aware TTL: site-only users' journal
    entries die with the account (anchored at its 1-hour expiry); permanent
    accounts journal without TTL."""
    await history_mod.log_event(user.kv, user.user_id, name, event_type,
                                ttl=store.remaining_ttl(user), **data)


async def _issue_key(db, user_id: str, label: str,
                     expires_at: float | None = None) -> str:
    api_key = store.new_api_key()
    await accounts.create_key_row(db, user_id, api_key, label, expires_at)
    return api_key


def _sse(obj: dict) -> str:
    return f"data: {json.dumps(obj)}\n\n"


async def _release_all_sessions(user: security.UserContext) -> int:
    records = await store.load_sessions(user.kv, user.user_id)
    released = 0
    for record in records.values():
        endpoint = record.get("endpoint")
        if not endpoint:
            continue
        try:
            await control.unassign(user.access_token, endpoint)
            released += 1
        except control.ApiError:
            pass
    return released


async def _ensure_fresh_creds(db, account: dict) -> None:
    """Login-time credential refresh (same margin as the request path)."""
    creds = await accounts.load_creds(db, account["user_id"])
    if not creds or not creds.get("refresh_token"):
        return
    if creds["expires_at"] - time.time() >= security.REFRESH_MARGIN_SECONDS:
        return
    try:
        token_response = await google_auth.refresh(creds["refresh_token"])
    except google_auth.AuthError:
        return  # keep stale creds; API calls will surface a clean 401
    await accounts.save_creds(db, account["user_id"],
                              accounts.creds_from_token_response(token_response),
                              account["email"])


async def _dettl_history(kv, user_id: str):
    """Re-save history journals WITHOUT ttl (site-only -> account migration:
    the account is now permanent, so its journal must stop expiring)."""
    listing = await kv.list(prefix=f"user:{user_id}:history:")
    items = listing.get("keys") if isinstance(listing, dict) else list(listing or [])
    for item in items:
        name = item.get("name") if isinstance(item, dict) else item
        if not name:
            continue
        raw = await kv.get(name)
        if raw:
            await kv.put(name, raw)


def _require_account(user: security.UserContext):
    if user.account_type != "password":
        raise control.ApiError(
            "API key management requires a permanent account — set a password via "
            "POST /account/password (site-only identities get no API keys).",
            status=403)


async def _run_code(user: security.UserContext, name: str | None, code: str,
                    timeout: float | None, *, prepare_hook=None,
                    allow_stdin: bool = False, env: dict | None = None,
                    on_output=None) -> dict:
    """Resolve the session, run WARMUP then ``code`` on its kernel, persist ids.

    ``prepare_hook(kern, record)`` optionally builds the ``on_message``
    interception hook for the main execute — the Phase-2 interactive flows
    (drive-mount, VM-side auth) use it to answer colab_request/input_request
    frames (phase2-reference.md §2).

    ``env`` prepends ``os.environ`` assignments to the executed code; the
    journal records the user's code plus env KEYS only (values may be secrets).
    """
    kv = user.kv
    resolved_name, record = await sessions.resolve_session(kv, user, name)
    kern = kernel_mod.ColabKernel(
        record["url"], record["token"],
        kernel_id=record.get("kernel_id"), session_id=record.get("session_id"),
    )
    run_code = (_env_prelude(env) + "\n" + code) if env else code
    try:
        await kern.ensure_kernel()
        await kern.connect()
        await kern.execute(WARMUP_CODE, timeout=DEFAULT_TIMEOUT)
        on_message = prepare_hook(kern, record) if prepare_hook else None
        outputs, exit_code = await kern.execute(run_code, timeout=timeout,
                                                allow_stdin=allow_stdin,
                                                on_message=on_message,
                                                on_output=on_output)
        record["kernel_id"] = kern.kernel_id
        record["session_id"] = kern._jupyter_session
        await sessions.save_record(kv, user, resolved_name, record)
        event_data = {"code": code, "outputs": outputs, "exit_code": exit_code}
        if env:
            event_data["env_keys"] = sorted(env)
        await _journal(user, resolved_name, "execution", **event_data)
        return {"session": resolved_name, "outputs": outputs, "exit_code": exit_code}
    except kernel_mod.KernelLostError as exc:
        await sessions.prune_record(kv, user, resolved_name)
        raise control.ApiError(f"{exc} The session record was pruned; create a new session.", status=410) from exc
    except kernel_mod.KernelTimeout as exc:
        raise control.ApiError(str(exc), status=504) from exc
    except kernel_mod.KernelError as exc:
        raise control.ApiError(str(exc), status=502) from exc
    finally:
        await kern.close()


async def _run_notebook(user: security.UserContext, name: str | None,
                        notebook: dict, timeout: float | None,
                        stop_on_error: bool) -> dict:
    """Execute an ipynb's code cells sequentially on one kernel connection.

    Markdown/raw cells pass through untouched; code cells get nbformat-shaped
    outputs + execution_count. With ``stop_on_error`` (default) the first cell
    producing an error output halts the run (Colab-UI semantics); the remaining
    cells stay unexecuted in the returned notebook.
    """
    kv = user.kv
    resolved_name, record = await sessions.resolve_session(kv, user, name)
    kern = kernel_mod.ColabKernel(
        record["url"], record["token"],
        kernel_id=record.get("kernel_id"), session_id=record.get("session_id"),
    )
    try:
        await kern.ensure_kernel()
        await kern.connect()
        await kern.execute(WARMUP_CODE, timeout=DEFAULT_TIMEOUT)
        cells = notebook.get("cells") or []
        executed = 0
        stopped = False
        for cell in cells:
            if not isinstance(cell, dict) or cell.get("cell_type") != "code":
                continue
            source = cell.get("source", "")
            if isinstance(source, list):
                source = "".join(source)
            outputs, exit_code = await kern.execute(source, timeout=timeout)
            executed += 1
            cell["outputs"] = history_mod._nb_outputs(outputs)
            cell["execution_count"] = executed
            await _journal(user, resolved_name, "execution",
                           code=source, outputs=outputs, exit_code=exit_code)
            if stop_on_error and any(o.get("type") == "error" for o in outputs):
                stopped = True
                break
        record["kernel_id"] = kern.kernel_id
        record["session_id"] = kern._jupyter_session
        await sessions.save_record(kv, user, resolved_name, record)
        return {"session": resolved_name, "cells_total": len(cells),
                "cells_executed": executed, "stopped_on_error": stopped,
                "notebook": notebook}
    except kernel_mod.KernelLostError as exc:
        await sessions.prune_record(kv, user, resolved_name)
        raise control.ApiError(f"{exc} The session record was pruned; create a new session.", status=410) from exc
    except kernel_mod.KernelTimeout as exc:
        raise control.ApiError(str(exc), status=504) from exc
    except kernel_mod.KernelError as exc:
        raise control.ApiError(str(exc), status=502) from exc
    finally:
        await kern.close()


async def _poll_auth_code(kv, user_id: str, name: str) -> str | None:
    """Poll the pending-auth KV record until a code lands or the deadline hits.

    None means cancel/deadline — the caller answers the prompt with "" so the
    kernel-side gcloud process fails cleanly instead of hanging.
    """
    deadline = time.monotonic() + AUTH_POLL_SECONDS
    while time.monotonic() < deadline:
        await asyncio.sleep(AUTH_POLL_INTERVAL)
        flow = await store.load_auth_flow(kv, user_id, name)
        if flow is None:
            return None
        if flow.get("code"):
            return flow["code"]
    return None


def create_app() -> FastAPI:
    app = FastAPI(title="Google Colab API", version="0.1.0",
                  description="Free-tier Google Colab runtimes as a REST service.")

    @app.exception_handler(control.ApiError)
    async def _api_error(_request: Request, exc: control.ApiError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(HTTPException)
    async def _http_error(_request: Request, exc: HTTPException):
        return JSONResponse({"error": exc.detail}, status_code=exc.status_code)

    @app.exception_handler(sessions.SessionNotFoundError)
    async def _session_not_found(_request: Request, exc: sessions.SessionNotFoundError):
        return JSONResponse({"error": str(exc)}, status_code=404)

    @app.exception_handler(sessions.SessionExistsError)
    async def _session_exists(_request: Request, exc: sessions.SessionExistsError):
        return JSONResponse({"error": f"Session {exc} already exists for this user."}, status_code=409)

    @app.exception_handler(sessions.SessionLostError)
    async def _session_lost(_request: Request, exc: sessions.SessionLostError):
        return JSONResponse({"error": str(exc)}, status_code=410)

    @app.exception_handler(google_auth.AuthError)
    async def _auth_error(_request: Request, exc: google_auth.AuthError):
        return JSONResponse({"error": str(exc)}, status_code=400)

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_request: Request, exc: RequestValidationError):
        # Keep the {"error": ...} contract for pydantic validation failures
        # (spec acceptance: consistent error shapes), instead of FastAPI's
        # default {"detail": [...]}.
        errors = exc.errors()
        first = errors[0] if errors else {}
        loc = "/".join(str(p) for p in first.get("loc", ())[1:]) or "request"
        return JSONResponse(
            {"error": f"Validation error at {loc}: {first.get('msg', 'invalid request')}"},
            status_code=422)

    @app.exception_handler(contents_mod.ContentsError)
    async def _contents_error(_request: Request, exc: contents_mod.ContentsError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.get("/health")
    async def health():
        return {"status": "ok"}

    @app.post("/auth/url")
    async def auth_url():
        kv = store.get_kv()
        state = secrets.token_urlsafe(16)
        url, code_verifier = google_auth.build_auth_url(state)
        await store.put_pending_state(kv, state, code_verifier)
        return {"auth_url": url, "state": state,
                "instructions": "Open auth_url, sign in with Google, copy the authorization code "
                                "shown on the page, then POST {code, state} to /auth/token."}

    @app.post("/auth/token")
    async def auth_token(body: AuthTokenRequest):
        """Exchange the authorization code.

        RETURNING account user (D1 has the email): Google OAuth proves account
        ownership -> issue a fresh API key directly. NEW identity -> SITE-ONLY
        pending account: 1-hour KV state + site token; a password (via
        POST /account/password, before expiry) is required to get a permanent
        account and API keys (user mandate 2026-12-16).
        """
        kv = store.get_kv()
        pending = await store.consume_pending_state(kv, body.state)
        if pending is None:
            raise control.ApiError("Invalid or expired state. Request a fresh URL via POST /auth/url.", status=400)
        try:
            token_response = await google_auth.exchange_code(body.code, pending["code_verifier"])
        except google_auth.AuthError as exc:
            raise control.ApiError(str(exc), status=400) from exc
        email = ""
        try:
            email = (await google_auth.tokeninfo(token_response["access_token"])).get("email", "")
        except google_auth.AuthError:
            pass
        db = accounts.get_db()
        account = await accounts.load_account_by_email(db, email) if email else None
        if account is not None:
            await accounts.save_creds(db, account["user_id"],
                                      accounts.creds_from_token_response(token_response), email)
            api_key = await _issue_key(db, account["user_id"], label="google-login")
            return {"account": "password", "api_key": api_key, "email": email,
                    "scope": token_response.get("scope"),
                    "expires_in": token_response.get("expires_in"),
                    "note": "Send this key as the X-API-Key header on all protected routes."}
        user_id = store.new_user_id()
        expires_at = time.time() + store.SITE_ONLY_TTL_SECONDS
        ttl = store.SITE_ONLY_TTL_SECONDS
        await store.save_google_creds(kv, user_id, token_response, ttl=ttl)
        await store.save_user_meta(kv, user_id, {
            "type": "site-only", "email": email,
            "created_at": time.time(), "expires_at": expires_at}, ttl=ttl)
        site_token = await store.create_site_token(kv, user_id, expires_at)
        return {"account": "site-only", "site_token": site_token, "email": email,
                "scope": token_response.get("scope"),
                "expires_in": token_response.get("expires_in"),
                "expires_at": expires_at, "requires_password": True,
                "instructions": "Use site_token as the X-API-Key header. To get a permanent "
                                "account + API keys, set a password via POST /account/password "
                                "BEFORE expires_at. If you skip, ALL your data — including active "
                                "sessions — is deleted at expires_at (1 hour)."}

    @app.post("/auth/login/prep")
    async def login_prep(body: LoginPrepRequest):
        """KDF parameters for a login attempt. ENUMERATION-SAFE: unknown emails
        receive a well-formed synthetic salt — the response shape is identical,
        so it leaks nothing about account existence."""
        db = accounts.get_db()
        account = await accounts.load_account_by_email(db, body.email)
        algorithm = "PBKDF2-HMAC-SHA256"
        if account is not None:
            return {"salt": account["pw_salt"], "iterations": account["kdf_iters"],
                    "algorithm": algorithm}
        return {"salt": base64.urlsafe_b64encode(os.urandom(16)).decode("ascii"),
                "iterations": accounts.KDF_ITERATIONS, "algorithm": algorithm}

    @app.post("/auth/login")
    async def login(body: LoginRequest):
        """Email + password login for permanent accounts. ``derived`` is the
        client-side PBKDF2 output (see /auth/login/prep for salt/params)."""
        db = accounts.get_db()
        account = await accounts.load_account_by_email(db, body.email)
        if account is None or not accounts.verify_pw(account["pw_hash"], body.derived):
            raise control.ApiError("Invalid email or password.", status=401)
        await accounts.update_last_login(db, account["user_id"])
        await _ensure_fresh_creds(db, account)
        api_key = await _issue_key(db, account["user_id"], label="login")
        return {"account": "password", "api_key": api_key, "email": account["email"],
                "note": "Send this key as the X-API-Key header on all protected routes."}

    @app.get("/auth/whoami")
    async def whoami(user: security.UserContext = Depends(security.current_user)):
        info = await google_auth.tokeninfo(user.access_token)
        return {"email": info.get("email"), "scope": info.get("scope"),
                "expires_in": info.get("expires_in"),
                "account": user.account_type, "account_expires_at": user.expires_at}

    @app.delete("/auth")
    async def logout(user: security.UserContext = Depends(security.current_user)):
        """Release all VMs, then split by account type.

        Permanent account: revoke ONLY the presented API key — the account,
        password, and Google creds survive in D1 for the next email+password
        login. Site-only: wipe everything (the 1-hour account is gone).
        """
        released = await _release_all_sessions(user)
        if user.account_type == "password":
            db = accounts.get_db()
            row = await accounts.load_key_row(db, user.api_key)
            if row is not None:
                await accounts.delete_key_row(db, row["id"])
            return {"logged_out": True, "sessions_released": released, "account": "kept",
                    "note": "API key revoked. Log in again with email + password (or Google). "
                            "Sessions that failed to release will be reclaimed by Colab when idle."}
        await store.delete_site_token(user.kv, user.api_key)
        purged = await store.purge_user(user.kv, user.user_id)
        return {"logged_out": True, "sessions_released": released, "account": "deleted",
                "purged_keys": purged,
                "note": "Sessions that failed to release will be reclaimed by Colab when idle."}

    @app.post("/account/password")
    async def set_password(body: PasswordSetupRequest,
                           user: security.UserContext = Depends(security.current_user)):
        """Upgrade a site-only identity to a permanent D1 account.

        The client derives the secret with PBKDF2-HMAC-SHA256 (600k iterations,
        Web Crypto) and sends {salt, derived}; the server stores the salt plus
        HMAC-SHA256(pepper, derived) ONLY. Google creds migrate KV -> D1 RAW
        (user instruction: no encoding layer); site-only KV state (meta, creds,
        site token) is removed; the sessions blob is re-saved WITHOUT ttl
        (persistent from now on) and pre-migration history entries lose their
        ttl too. Returns the first permanent API key.
        """
        if user.account_type != "site-only":
            raise control.ApiError(
                "This account already has a password — log in with email + password.", status=409)
        kv = user.kv
        db = accounts.get_db()
        await accounts.create_account(db, user.user_id, user.email, body.salt,
                                      accounts.pw_hmac(body.derived), accounts.KDF_ITERATIONS)
        creds = await store.load_google_creds(kv, user.user_id)
        if creds:
            await accounts.save_creds(db, user.user_id, creds, user.email)
        await store.delete_google_creds(kv, user.user_id)
        await store.delete_user_meta(kv, user.user_id)
        await store.delete_site_token(kv, user.api_key)
        sessions_blob = await store.load_sessions(kv, user.user_id)
        await store.save_sessions(kv, user.user_id, sessions_blob)
        await _dettl_history(kv, user.user_id)
        api_key = await _issue_key(db, user.user_id, label="primary")
        return {"account": "password", "api_key": api_key, "email": user.email,
                "note": "Permanent account created. Keep this API key safe — keys are shown once."}

    @app.get("/account/keys")
    async def list_api_keys(user: security.UserContext = Depends(security.current_user)):
        _require_account(user)
        db = accounts.get_db()
        rows = await accounts.list_keys(db, user.user_id)
        return [{"id": r["id"], "label": r["label"], "key_prefix": r["key_prefix"],
                 "created_at": r["created_at"], "expires_at": r["expires_at"],
                 "last_used_at": r["last_used_at"]} for r in rows]

    @app.post("/account/keys")
    async def create_api_key(body: CreateKeyRequest,
                             user: security.UserContext = Depends(security.current_user)):
        _require_account(user)
        db = accounts.get_db()
        api_key = await _issue_key(db, user.user_id, label=body.label,
                                   expires_at=body.expires_at)
        return {"api_key": api_key, "label": body.label, "expires_at": body.expires_at,
                "note": "Shown exactly once — store it now. Send as X-API-Key."}

    @app.delete("/account/keys/{key_id}")
    async def delete_api_key(key_id: int,
                             user: security.UserContext = Depends(security.current_user)):
        _require_account(user)
        db = accounts.get_db()
        row = await accounts.load_key_by_id(db, key_id, user.user_id)
        if row is None:
            raise control.ApiError(f"API key {key_id} not found.", status=404)
        await accounts.delete_key_row(db, key_id)
        return {"deleted": key_id}

    # NOT `/account`: Workers Static Assets owns the clean URL `/account`
    # (account.html) and answers non-GET methods there with 405 before the
    # Worker runs. Live browser test 2026-12-16 caught that; keep API paths
    # off the asset clean URLs.
    @app.post("/account/delete")
    async def delete_account(body: DeleteAccountRequest,
                             user: security.UserContext = Depends(security.current_user)):
        """Destructive: verify the password, release all VMs, delete every trace
        (D1 rows + all KV state)."""
        _require_account(user)
        db = accounts.get_db()
        account = await accounts.load_account(db, user.user_id)
        if account is None or not accounts.verify_pw(account["pw_hash"], body.derived):
            raise control.ApiError("Invalid email or password.", status=401)
        released = await _release_all_sessions(user)
        await accounts.delete_user_data(db, user.user_id)
        await store.purge_user(user.kv, user.user_id)
        return {"deleted": True, "sessions_released": released}

    @app.post("/sessions")
    async def create_session(body: CreateSessionRequest,
                             user: security.UserContext = Depends(security.current_user)):
        record = await sessions.create_session(user.kv, user, body.hardware, body.name)
        await _journal(user, record["name"], "session_created", hardware=record["hardware"])
        return _session_view(record)

    @app.get("/sessions")
    async def list_sessions(user: security.UserContext = Depends(security.current_user)):
        kv = user.kv
        local = await store.load_sessions(kv, user.user_id)
        if not local:
            return []
        server = await control.list_assignments(user.access_token)
        server_endpoints = {a.get("endpoint") for a in server}
        dead = [name for name, record in local.items() if record.get("endpoint") not in server_endpoints]
        for name in dead:
            del local[name]
        if dead:
            await store.save_sessions(kv, user.user_id, local, ttl=store.remaining_ttl(user))
        return [_session_view(record) for record in local.values()]

    @app.post("/sessions/recover")
    async def recover_sessions_route(body: RecoverRequest = RecoverRequest(),
                                     user: security.UserContext = Depends(security.current_user)):
        """Reconcile local records with live server assignments.

        Surviving records are refreshed (proxy token + kernel re-attach via a
        ``GET /api/kernels`` probe); records whose VM vanished are pruned.
        Server-side VMs with no local record are listed as ``untracked`` —
        pass ``{"adopt": true}`` to adopt them under new auto-generated names.
        """
        return await sessions.recover_sessions(user.kv, user, body.adopt)

    @app.get("/sessions/{name}")
    async def get_session(name: str, user: security.UserContext = Depends(security.current_user)):
        _, record = await sessions.resolve_session(user.kv, user, name)
        return _session_view(record)

    @app.delete("/sessions/{name}")
    async def delete_session(name: str, user: security.UserContext = Depends(security.current_user)):
        _, record = await sessions.resolve_session(user.kv, user, name)
        try:
            await control.unassign(user.access_token, record["endpoint"])
        except control.ApiError as exc:
            raise control.ApiError(
                f"Failed to release session: {exc.message} The record was kept; retry DELETE /sessions/{name}.",
                status=502) from exc
        await sessions.delete_record(user.kv, user, name)
        await _journal(user, name, "session_terminated")
        return {"stopped": name}

    @app.post("/sessions/{name}/restart-kernel")
    async def restart_kernel(name: str, user: security.UserContext = Depends(security.current_user)):
        _, record = await sessions.resolve_session(user.kv, user, name)
        record["kernel_id"] = None
        record["session_id"] = None
        await sessions.save_record(user.kv, user, name, record)
        await _journal(user, name, "kernel_restart")
        return {"restarted": name,
                "note": "The next exec starts a fresh kernel; previous kernel state is discarded."}

    @app.post("/sessions/{name}/exec")
    async def exec_code(name: str, body: ExecRequest,
                        user: security.UserContext = Depends(security.current_user)):
        timeout = DEFAULT_TIMEOUT if body.timeout is None else body.timeout
        return await _run_code(user, name, body.code, timeout, env=body.env)

    @app.post("/sessions/{name}/exec-stream")
    async def exec_stream(name: str, body: ExecRequest,
                          user: security.UserContext = Depends(security.current_user)):
        """SSE streaming exec (phase 3): outputs arrive as the kernel produces
        them. Verified live on the Workers runtime before building (HANDOFF §6).

        Events: ``{type:"started", session}`` / ``{type:"output", output:{…}}``
        / ``{type:"done", session, exit_code}`` / ``{type:"error", status,
        message}``; ``": keep-alive"`` comments every 15 s of silence. Errors
        that occur after the stream starts (missing session, kernel failure)
        arrive as error EVENTS — the HTTP status is already 200 by then. A
        client disconnect may interrupt the exec; kernel state persists either
        way. Completion semantics are unchanged (execute_reply + parent-matched
        idle); ``on_output`` only observes post-filtering outputs.
        """
        timeout = DEFAULT_TIMEOUT if body.timeout is None else body.timeout
        queue: asyncio.Queue = asyncio.Queue()

        def push(output: dict):
            queue.put_nowait(output)

        async def run():
            return await _run_code(user, name, body.code, timeout,
                                   env=body.env, on_output=push)

        task = asyncio.create_task(run())

        async def events():
            yield _sse({"type": "started", "session": name})
            while True:
                if task.done():
                    while not queue.empty():
                        yield _sse({"type": "output", "output": queue.get_nowait()})
                    break
                try:
                    output = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield _sse({"type": "output", "output": output})
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
            result = None
            try:
                result = task.result()
            except control.ApiError as exc:
                yield _sse({"type": "error", "status": exc.status, "message": exc.message})
            except sessions.SessionNotFoundError as exc:
                yield _sse({"type": "error", "status": 404, "message": str(exc)})
            except sessions.SessionLostError as exc:
                yield _sse({"type": "error", "status": 410, "message": str(exc)})
            except kernel_mod.KernelError as exc:
                yield _sse({"type": "error", "status": 502, "message": str(exc)})
            except Exception as exc:
                yield _sse({"type": "error", "status": 500,
                            "message": f"{type(exc).__name__}: {exc}"})
            if result is not None:
                yield _sse({"type": "done", "session": result["session"],
                            "exit_code": result["exit_code"]})

        return StreamingResponse(events(), media_type="text/event-stream")

    @app.post("/sessions/{name}/execute-notebook")
    async def execute_notebook(name: str, body: ExecuteNotebookRequest,
                               user: security.UserContext = Depends(security.current_user)):
        timeout = DEFAULT_TIMEOUT if body.timeout is None else body.timeout
        return await _run_notebook(user, name, body.notebook, timeout, body.stop_on_error)

    @app.post("/sessions/{name}/install")
    async def install_packages(name: str, body: InstallRequest,
                               user: security.UserContext = Depends(security.current_user)):
        code = (
            "import subprocess, sys\n"
            f"pkgs = {body.packages!r}\n"
            "try:\n"
            "    subprocess.run([sys.executable, '-m', 'uv', 'pip', 'install', '--system', *pkgs], check=True)\n"
            "except Exception:\n"
            "    subprocess.run([sys.executable, '-m', 'pip', 'install', *pkgs], check=True)\n"
        )
        return await _run_code(user, name, code, INSTALL_TIMEOUT)

    @app.post("/sessions/{name}/drive-mount")
    async def drive_mount(name: str, body: DriveMountRequest,
                          user: security.UserContext = Depends(security.current_user)):
        """Mount Google Drive — two-call pattern (phase2-reference.md §3).

        Call 1 (no prior Drive consent): the colab_request hook dryruns the
        credentials propagation, gets the consent URL, replies anyway so
        drive.mount() fails cleanly → 202 {status: "needs_drive_auth",
        auth_url}. The user consents, then the SAME call returns
        {status: "mounted"}.
        """
        state = {"consent_url": None, "propagated": False}

        def prepare_hook(kern, record):
            async def hook(msg: dict):
                header = msg.get("header") or {}
                if header.get("msg_type") != "colab_request":
                    return
                state["saw_colab_request"] = True
                content = msg.get("content") or {}
                kernel_mod._log(f"colab_request content: {json.dumps(content)[:200]}")
                if (content.get("request") or {}).get("authType") != "dfs_ephemeral":
                    return
                colab_msg_id = (msg.get("metadata") or {}).get("colab_msg_id")
                if colab_msg_id is None:
                    return
                try:
                    result, consent_url = await control.drive_credentials_flow(
                        user.access_token, record["endpoint"])
                    kernel_mod._log(f"drivefs flow: {result}")
                    if result == "needs_consent":
                        state["consent_url"] = consent_url
                    else:
                        state["propagated"] = True
                except Exception as exc:
                    # Never let a propagation error hang drivefs (reply in finally),
                    # but DO surface what happened instead of swallowing it.
                    state["error"] = f"{type(exc).__name__}: {exc}"
                    kernel_mod._log(f"drivefs flow error: {state['error']}")
                finally:
                    await kern.send_colab_reply(colab_msg_id, header)
            return hook

        code = (
            "from google.colab import drive\n"
            f"drive.mount({body.path!r}, force_remount={body.force_remount})\n"
        )
        result = await _run_code(user, name, code, DRIVE_MOUNT_TIMEOUT,
                                 prepare_hook=prepare_hook)
        outputs = result["outputs"]
        if state["consent_url"] and not state["propagated"]:
            return JSONResponse(status_code=202, content={
                "status": "needs_drive_auth",
                "auth_url": state["consent_url"],
                "outputs": outputs,
                "message": "Visit auth_url to grant Drive access, then call this endpoint again.",
            })
        if any(o.get("type") == "error" for o in outputs):
            content = {
                "status": "failed",
                "outputs": outputs,
                "message": "Drive mount failed. See outputs for details.",
            }
            content["debug"] = {  # propagation-side diagnostics (no tokens/URLs by construction)
                "saw_colab_request": state.get("saw_colab_request", False),
                "error": state.get("error"),
            }
            return JSONResponse(status_code=500, content=content)
        return {"status": "mounted", "mount_path": body.path, "outputs": outputs}

    @app.post("/sessions/{name}/auth")
    async def session_auth(name: str,
                           user: security.UserContext = Depends(security.current_user)):
        """VM-side GCP auth — blocked request + KV polling (HANDOFF §7 design A).

        The gcloud fallback's OAuth URL only appears inside an input_request
        PROMPT and its code is PKCE-bound to that gcloud process instance, so
        the flow must stay inside ONE kernel execution: this request blocks
        (up to ~10 min, CLI parity) while a hook captures the URL to KV and
        polls for the code. Client contract:
          1. POST /sessions/{n}/auth          (this request; blocks to the end)
          2. GET  /sessions/{n}/auth/status   -> {status: awaiting_code, auth_url}
          3. user visits auth_url, copies the code
          4. POST /sessions/{n}/auth/complete {code}
          5. this request returns {status: authenticated | failed, outputs}
        """
        kv = user.kv

        def prepare_hook(kern, record):
            async def hook(msg: dict):
                header = msg.get("header") or {}
                mtype = header.get("msg_type")
                if mtype == "colab_request":
                    colab_id = (msg.get("metadata") or {}).get("colab_msg_id")
                    if colab_id is not None:
                        await kern.send_colab_reply(colab_id, header)
                elif mtype == "input_request":
                    content = msg.get("content") or {}
                    prompt = content.get("prompt") or ""
                    match = AUTH_URL_PATTERN.search(prompt)
                    existing = await store.load_auth_flow(kv, user.user_id, name)
                    if existing and existing.get("code"):
                        await store.delete_auth_flow(kv, user.user_id, name)
                        await kern.send_input_reply(existing["code"], header)
                        return
                    await store.save_auth_flow(kv, user.user_id, name, {
                        "url": match.group(0) if match else None,
                        "prompt": prompt[:500], "status": "awaiting_code",
                        "created": time.time()})
                    code = await _poll_auth_code(kv, user.user_id, name)
                    await store.delete_auth_flow(kv, user.user_id, name)
                    # code None (deadline/cancel) -> answer "" so gcloud fails
                    # cleanly instead of hanging until the idle timeout
                    await kern.send_input_reply(code or "", header)
            return hook

        code = (
            "import os\n"
            "os.environ['USE_AUTH_EPHEM'] = '0'\n"
            "from google.colab import auth\n"
            "auth.authenticate_user()\n"
        )
        result = await _run_code(user, name, code, AUTH_FLOW_TIMEOUT,
                                 prepare_hook=prepare_hook, allow_stdin=True)
        outputs = result["outputs"]
        has_error = any(o.get("type") == "error" for o in outputs)
        return {"status": "failed" if has_error else "authenticated", "outputs": outputs}

    @app.get("/sessions/{name}/auth/status")
    async def auth_status(name: str,
                          user: security.UserContext = Depends(security.current_user)):
        flow = await store.load_auth_flow(user.kv, user.user_id, name)
        if flow is None:
            return {"status": "idle",
                    "message": f"No pending flow. POST /sessions/{name}/auth starts one "
                               "(that request blocks until the flow finishes); poll this "
                               "endpoint for the auth_url."}
        return {"status": flow.get("status", "awaiting_code"), "auth_url": flow.get("url")}

    @app.post("/sessions/{name}/auth/complete")
    async def auth_complete(name: str, body: AuthCompleteRequest,
                            user: security.UserContext = Depends(security.current_user)):
        flow = await store.load_auth_flow(user.kv, user.user_id, name)
        if flow is None:
            raise control.ApiError(
                f"No pending auth flow for {name!r} — POST /sessions/{name}/auth first.",
                status=404)
        flow["code"] = body.code
        flow["status"] = "code_delivered"
        await store.save_auth_flow(user.kv, user.user_id, name, flow)
        return {"delivered": True,
                "message": "Code delivered; the blocked POST /auth request will finish shortly."}

    @app.post("/sessions/{name}/keep-alive")
    async def keep_alive_session(name: str,
                                 user: security.UserContext = Depends(security.current_user)):
        """Best-effort tunnel ping against idle reclamation."""
        _, record = await sessions.resolve_session(user.kv, user, name)
        ok = await control.keep_alive(user.access_token, record["endpoint"])
        return {"status": "ok" if ok else "failed", "endpoint": record["endpoint"],
                "note": None if ok else "Ping failed; the session may still be alive."}

    @app.get("/sessions/{name}/files")
    async def list_files(name: str, path: str = FILES_DEFAULT_PATH,
                         user: security.UserContext = Depends(security.current_user)):
        _, record = await sessions.resolve_session(user.kv, user, name)
        client = contents_mod.ContentsClient(record["url"], record["token"])
        listing = await client.list_dir(path)
        await _journal(user, name, "file_operation", op="ls", path=path)
        return listing

    @app.put("/sessions/{name}/files")
    async def upload_file(name: str, body: UploadRequest,
                          user: security.UserContext = Depends(security.current_user)):
        if not body.path.strip("/"):
            raise control.ApiError("path must not be empty.", status=422)
        _, record = await sessions.resolve_session(user.kv, user, name)
        client = contents_mod.ContentsClient(record["url"], record["token"])
        await client.upload(body.content_b64, body.path)
        await _journal(user, name, "file_operation", op="upload", path=body.path)
        return {"uploaded": body.path}

    @app.post("/sessions/{name}/files/upload")
    async def upload_file_stream(name: str, request: Request, path: str = Query(...),
                                 user: security.UserContext = Depends(security.current_user)):
        """Streaming upload: the request body IS the file's raw bytes.

        ``Content-Type: application/octet-stream``; the path comes from the
        ``path`` query parameter (e.g. ``curl -X POST '.../files/upload?path=
        content/big.bin' --data-binary @big.bin``). No JSON/base64 wrapping on
        the client side; the Worker forwards the bytes to the Jupyter Contents
        API as one base64 PUT, so the Colab-side size limits still apply.
        (Raw-body instead of multipart/form-data: keeps the runtime dependency
        fastapi-only — multipart parsing would require python-multipart.)
        """
        if not path.strip("/"):
            raise control.ApiError("path must not be empty.", status=422)
        _, record = await sessions.resolve_session(user.kv, user, name)
        client = contents_mod.ContentsClient(record["url"], record["token"])
        chunks: list[bytes] = []
        total = 0
        async for chunk in request.stream():
            total += len(chunk)
            if total > MAX_STREAM_UPLOAD_BYTES:
                raise control.ApiError(
                    f"Upload exceeds the {MAX_STREAM_UPLOAD_BYTES // (1024 * 1024)} MB limit.",
                    status=413)
            chunks.append(chunk)
        data = b"".join(chunks)
        await client.upload(base64.b64encode(data).decode("ascii"), path)
        await _journal(user, name, "file_operation", op="upload", path=path, bytes=total)
        return {"uploaded": path, "bytes": total}

    @app.get("/sessions/{name}/files/content")
    async def download_file(name: str, path: str,
                            user: security.UserContext = Depends(security.current_user)):
        _, record = await sessions.resolve_session(user.kv, user, name)
        client = contents_mod.ContentsClient(record["url"], record["token"])
        data = await client.download(path)
        await _journal(user, name, "file_operation", op="download", path=path)
        media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
        return Response(content=data, media_type=media_type)

    @app.delete("/sessions/{name}/files")
    async def delete_file(name: str, path: str,
                          user: security.UserContext = Depends(security.current_user)):
        _, record = await sessions.resolve_session(user.kv, user, name)
        client = contents_mod.ContentsClient(record["url"], record["token"])
        await client.rm(path)
        await _journal(user, name, "file_operation", op="delete", path=path)
        return {"deleted": path}

    @app.get("/sessions/{name}/history")
    async def get_session_history(name: str,
                                  user: security.UserContext = Depends(security.current_user)):
        """Per-session event journal (survives session deletion)."""
        events = await history_mod.get_history(user.kv, user.user_id, name)
        return {"session": name, "count": len(events), "events": events}

    @app.get("/sessions/{name}/history/export")
    async def export_session_history(name: str, format: str = Query("ipynb"),
                                     user: security.UserContext = Depends(security.current_user)):
        events = await history_mod.get_history(user.kv, user.user_id, name)
        try:
            content, media_type, filename = history_mod.export_history(events, name, format)
        except ValueError as exc:
            raise control.ApiError(str(exc), status=422) from exc
        return Response(content=content, media_type=media_type,
                        headers={"Content-Disposition": f'attachment; filename="{filename}"'})

    @app.post("/automation/run")
    async def automation_run(body: AutomationRunRequest,
                             user: security.UserContext = Depends(security.current_user)):
        """Ephemeral one-shot: provision -> exec -> release in ONE request.

        No session record is created (nothing to recover or clean up later);
        the VM is always unassigned in ``finally`` — even when the kernel dies
        or the code errors. Quota (429) and auth failures propagate before any
        VM exists.
        """
        assignment = await control.assign(user.access_token, body.hardware)
        endpoint = assignment.get("endpoint")
        proxy = assignment.get("runtimeProxyInfo") or {}
        url, token = proxy.get("url"), proxy.get("token")
        if not endpoint or not url or not token:
            raise control.ApiError("Colab assign response missing proxy info; run aborted.")
        kern = kernel_mod.ColabKernel(url, token)
        warning = None
        try:
            await kern.ensure_kernel()
            await kern.connect()
            await kern.execute(WARMUP_CODE, timeout=DEFAULT_TIMEOUT)
            outputs, exit_code = await kern.execute(body.code, timeout=body.timeout)
        except kernel_mod.KernelLostError as exc:
            raise control.ApiError(f"{exc} The ephemeral VM was released.", status=410) from exc
        except kernel_mod.KernelTimeout as exc:
            raise control.ApiError(str(exc), status=504) from exc
        except kernel_mod.KernelError as exc:
            raise control.ApiError(str(exc), status=502) from exc
        finally:
            await kern.close()
            try:
                await control.unassign(user.access_token, endpoint)
            except control.ApiError:
                warning = "VM release failed; Colab will reclaim it when idle."
        result = {"outputs": outputs, "exit_code": exit_code,
                  "hardware": body.hardware, "endpoint": endpoint}
        if warning:
            result["warning"] = warning
        return result

    @app.get("/usage")
    async def usage(user: security.UserContext = Depends(security.current_user)):
        return await control.ccu_info(user.access_token)

    return app