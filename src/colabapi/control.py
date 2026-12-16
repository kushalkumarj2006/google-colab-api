"""Colab control plane: runtime assignment lifecycle on colab.research.google.com.

Endpoints (all require the user's Google access token as Bearer auth):
  GET  /tun/m/assign?nbh=...      -> existing assignment OR {token: <xsrf>}
  POST /tun/m/assign?nbh=...      -> provision (X-Goog-Colab-Token: <xsrf>)
  GET  /tun/m/assignments         -> list
  GET  /tun/m/unassign/{endpoint} -> {token: <xsrf>}
  POST /tun/m/unassign/{endpoint} -> release
  GET  /tun/m/ccu-info            -> compute-unit balance
  GET  /tun/m/credentials-propagation/{endpoint} -> {token: <xsrf>}  (drive mount)
  POST /tun/m/credentials-propagation/{endpoint} -> dryrun / propagate (drive mount)
"""

import asyncio
import json
import uuid

from . import net

COLAB_DOMAIN = "https://colab.research.google.com"
CLIENT_AGENT = "colab-api"

# Free tier only (user constraint): cpu and t4. No Pro shapes, no TPU, no paid GPUs.
HARDWARE = {
    "cpu": ("DEFAULT", "NONE"),
    "t4": ("GPU", "T4"),
}

RETRY_STATUSES = {502, 503, 504}
MAX_ASSIGN_ATTEMPTS = 3
ASSIGN_BACKOFF_SECONDS = 5.0


class ApiError(Exception):
    """Upstream Colab API failure with a user-safe message."""

    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


class QuotaError(ApiError):
    """HTTP 412: too many active sessions / capacity limit."""

    def __init__(self, message: str = "Quota limit reached: too many active sessions. Stop a session and retry."):
        super().__init__(message, status=429)


def notebook_hash(uuid_val: uuid.UUID | None = None) -> str:
    """Colab's nbh encoding: uuid str with '-'->'_' right-padded with dots to 44."""
    uuid_str = str(uuid_val or uuid.uuid4())
    return uuid_str.replace("-", "_") + "." * (44 - len(uuid_str))


def _headers(access_token: str, extra: dict | None = None) -> dict:
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "X-Colab-Client-Agent": CLIENT_AGENT,
    }
    if extra:
        headers.update(extra)
    return headers


async def _request(access_token: str, method: str, path: str, *, params: dict | None = None,
                   extra_headers: dict | None = None, json_body: object | None = None):
    url = COLAB_DOMAIN + path
    query = {"authuser": "0"}
    if params:
        query.update(params)
    status, text = await net.http_request(
        method, url, headers=_headers(access_token, extra_headers), json_body=json_body, params=query
    )
    if status in (401, 403):
        raise ApiError(
            "Google authentication rejected by the Colab backend (expired token or missing "
            "colaboratory/userinfo.email scopes). Re-authenticate via /auth/url.",
            status=401,
        )
    if status == 412:
        raise QuotaError()
    if status < 200 or status >= 300:
        raise ApiError(f"Colab backend returned HTTP {status} for {method} {path}.", status=status)
    return net.parse_json(text)


async def list_assignments(access_token: str) -> list[dict]:
    data = await _request(access_token, "GET", "/tun/m/assignments")
    if isinstance(data, dict):
        return data.get("assignments") or []
    return []


async def assign(access_token: str, hardware: str) -> dict:
    """Provision a runtime. Returns the assignment dict (endpoint + runtimeProxyInfo).

    GET-then-POST XSRF flow. On retryable failures the loop re-GETs first, which
    reconciles an uncertain POST: if the VM was actually created, the GET returns
    the existing assignment instead of provisioning a second one.
    """
    if hardware not in HARDWARE:
        raise ApiError(f"Unsupported hardware {hardware!r}; free-tier options: cpu, t4.", status=422)
    variant, accelerator = HARDWARE[hardware]
    nbh = notebook_hash()
    params = {"nbh": nbh, "variant": variant, "accelerator": accelerator}

    last_error: Exception | None = None
    for attempt in range(MAX_ASSIGN_ATTEMPTS):
        try:
            existing = await _request(access_token, "GET", "/tun/m/assign", params=params)
            if isinstance(existing, dict) and existing.get("endpoint"):
                return existing
            xsrf = (existing or {}).get("token")
            if not xsrf:
                raise ApiError("Colab assign probe returned no XSRF token.")
            return await _request(
                access_token, "POST", "/tun/m/assign",
                params=params, extra_headers={"X-Goog-Colab-Token": xsrf},
            )
        except QuotaError:
            raise
        except ApiError as exc:
            last_error = exc
            if exc.status not in RETRY_STATUSES or attempt == MAX_ASSIGN_ATTEMPTS - 1:
                raise
        except net.HttpError as exc:
            last_error = exc
            if attempt == MAX_ASSIGN_ATTEMPTS - 1:
                raise ApiError(f"Colab backend unreachable: {exc}") from exc
        await asyncio.sleep(ASSIGN_BACKOFF_SECONDS * (2 ** attempt))
    raise ApiError(f"Colab assign failed: {last_error}")


async def unassign(access_token: str, endpoint: str):
    data = await _request(access_token, "GET", f"/tun/m/unassign/{endpoint}")
    xsrf = (data or {}).get("token")
    if not xsrf:
        raise ApiError("Unassign probe returned no XSRF token.")
    await _request(access_token, "POST", f"/tun/m/unassign/{endpoint}",
                   extra_headers={"X-Goog-Colab-Token": xsrf})


async def ccu_info(access_token: str) -> dict:
    data = await _request(access_token, "GET", "/tun/m/ccu-info")
    data = data or {}
    return {
        "current_balance": data.get("currentBalance"),
        "consumption_rate_hourly": data.get("consumptionRateHourly"),
        "assignments_count": data.get("assignmentsCount"),
    }


async def keep_alive(access_token: str, endpoint: str) -> bool:
    """Best-effort tunnel ping against idle reclamation (phase2-reference.md §5)."""
    try:
        await _request(access_token, "GET", f"/tun/m/{endpoint}/keep-alive/",
                       extra_headers={"X-Colab-Tunnel": "Google"})
        return True
    except (ApiError, net.HttpError):
        return False


# --- Drive credential propagation (dfs_ephemeral; phase2-reference.md §3) ---

# authuser=0 is REQUIRED on the propagation POSTs (the CLI sends it on GET and
# both POSTs; a live 400 with an unparseable body was the result of omitting
# it from the POSTs — 2026-12-16).
DRIVE_PROPAGATION_PARAMS = {
    "authuser": "0",
    "authtype": "dfs_ephemeral",
    "version": "2",
    "propagate": "true",
    "record": "false",
}


def _multipart_file_id() -> tuple[str, str]:
    """Multipart body for the credentials-propagation POST.

    Byte-for-byte the shape requests produces for
    ``files={"file_id": (None, "empty.ipynb")}`` (verified against requests
    2.34.2 on 2026-12-16 after a live HTTP 400): a PLAIN TEXT field
    ``file_id`` whose value is the string ``empty.ipynb`` — no ``filename``
    parameter, no per-part Content-Type.
    """
    boundary = uuid.uuid4().hex
    body = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file_id"\r\n'
        "\r\n"
        "empty.ipynb\r\n"
        f"--{boundary}--\r\n"
    )
    return body, f"multipart/form-data; boundary={boundary}"


def _parse_lenient(text: str) -> dict:
    try:
        data = net.parse_json(text)
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


async def drive_credentials_flow(access_token: str, endpoint: str) -> tuple[str, str | None]:
    """Run the dfs_ephemeral Drive-credential handshake for a VM.

    CLI-faithful sequence (google-colab-cli commands/automation.py): GET (XSRF)
    → dryrun POST → **real POST unconditionally**. The dryrun only probes; the
    real POST is what consumes a grant registered by browser consent, and it
    checks against the account/endpoint — NOT against the dryrun's own state
    token (live evidence 2026-12-16: re-dryrunning after consent kept returning
    the consent URI, while the CLI's real-POST-after-consent succeeds).

    Returns ``("propagated", None)`` when the real POST succeeded, otherwise
    ``("needs_consent", consent_url)`` when a consent URI was seen; raises
    ApiError on hard failures with no consent URI. Both POSTs are lenient
    about status codes (the CLI inspects bodies either way).
    """
    path = f"/tun/m/credentials-propagation/{endpoint}"
    probe = await _request(access_token, "GET", path,
                           params={**DRIVE_PROPAGATION_PARAMS, "dryrun": "true"})
    xsrf = (probe or {}).get("token")
    if not xsrf:
        raise ApiError("Credentials-propagation probe returned no XSRF token.")
    body, content_type = _multipart_file_id()
    headers = {**_headers(access_token), "X-Goog-Colab-Token": xsrf,
               "Content-Type": content_type}
    dry_status, dry_text = await net.http_request(
        "POST", COLAB_DOMAIN + path, headers=headers,
        params={**DRIVE_PROPAGATION_PARAMS, "dryrun": "true"}, body=body)
    dry = _parse_lenient(dry_text)
    consent_url = None
    if not (200 <= dry_status < 300) or not dry.get("success"):
        consent_url = dry.get("unauthorized_redirect_uri")
    real_status, real_text = await net.http_request(
        "POST", COLAB_DOMAIN + path, headers=headers,
        params={**DRIVE_PROPAGATION_PARAMS, "dryrun": "false"}, body=body)
    real = _parse_lenient(real_text)
    if 200 <= real_status < 300 and real.get("success"):
        return "propagated", None
    if consent_url:
        return "needs_consent", consent_url
    raise ApiError(
        f"Drive credentials propagation failed (dryrun HTTP {dry_status}, "
        f"real HTTP {real_status}): {json.dumps(real or dry)[:200]}", status=502)