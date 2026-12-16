"""Session record resolution: auto-pick, proxy-token refresh, stale pruning."""

import time
import uuid

from . import control, kernel, store

REFRESH_MARGIN_SECONDS = 300

# Assignment ``variant`` ints (google-colab-cli client.py AssignmentVariant):
# 0=DEFAULT, 1=GPU, 2=TPU. Used only to LABEL adopted VMs; this service still
# only ever CREATES cpu/t4 (free-tier constraint).
_VARIANT_HARDWARE = {0: "cpu", 1: "t4", 2: "tpu"}


class SessionNotFoundError(Exception):
    pass


class SessionLostError(Exception):
    """The server-side assignment is gone; the local record has been pruned."""


async def create_session(kv, user, hardware: str, name: str | None = None) -> dict:
    sessions = await store.load_sessions(kv, user.user_id)
    if name is None:
        name = uuid.uuid4().hex[:6]
    if name in sessions:
        raise SessionExistsError(name)
    assignment = await control.assign(user.access_token, hardware)
    proxy = assignment.get("runtimeProxyInfo") or {}
    record = {
        "name": name,
        "hardware": hardware,
        "endpoint": assignment.get("endpoint"),
        "url": proxy.get("url"),
        "token": proxy.get("token"),
        "token_expires_at": time.time() + int(proxy.get("tokenExpiresInSeconds", 3600)),
        "kernel_id": None,
        "session_id": None,
        "created_at": time.time(),
    }
    if not record["endpoint"] or not record["url"] or not record["token"]:
        raise control.ApiError("Colab assign response missing proxy info; session not created.")
    sessions[name] = record
    await store.save_sessions(kv, user.user_id, sessions, ttl=store.remaining_ttl(user))
    return record


class SessionExistsError(Exception):
    pass


async def resolve_session(kv, user, name: str | None = None):
    """Return (name, record). Auto-picks when exactly one session exists locally."""
    sessions = await store.load_sessions(kv, user.user_id)
    if not sessions:
        raise SessionNotFoundError("No active sessions. Create one with POST /sessions.")
    if name is None:
        if len(sessions) > 1:
            raise SessionNotFoundError(f"Multiple sessions exist; specify one: {sorted(sessions)}")
        name = next(iter(sessions))
    record = sessions.get(name)
    if record is None:
        raise SessionNotFoundError(f"Session {name!r} not found.")
    record = await _refresh(kv, user, sessions, name, record)
    return name, record


async def _refresh(kv, user, sessions: dict, name: str, record: dict) -> dict:
    """Refresh the proxy token within the expiry margin; prune vanished assignments."""
    expires_at = record.get("token_expires_at") or 0
    if expires_at - time.time() > REFRESH_MARGIN_SECONDS:
        return record
    assignments = await control.list_assignments(user.access_token)
    match = next((a for a in assignments if a.get("endpoint") == record.get("endpoint")), None)
    if match is None:
        del sessions[name]
        await store.save_sessions(kv, user.user_id, sessions, ttl=store.remaining_ttl(user))
        raise SessionLostError(f"Session {name!r} no longer exists on the server; record pruned.")
    proxy = match.get("runtimeProxyInfo") or {}
    record["token"] = proxy.get("token", record["token"])
    record["url"] = proxy.get("url", record["url"])
    record["token_expires_at"] = time.time() + int(proxy.get("tokenExpiresInSeconds", 3600))
    sessions[name] = record
    await store.save_sessions(kv, user.user_id, sessions, ttl=store.remaining_ttl(user))
    return record


async def save_record(kv, user, name: str, record: dict):
    sessions = await store.load_sessions(kv, user.user_id)
    sessions[name] = record
    await store.save_sessions(kv, user.user_id, sessions, ttl=store.remaining_ttl(user))


async def delete_record(kv, user, name: str):
    sessions = await store.load_sessions(kv, user.user_id)
    sessions.pop(name, None)
    await store.save_sessions(kv, user.user_id, sessions, ttl=store.remaining_ttl(user))


async def prune_record(kv, user, name: str):
    """Remove a dead record without touching the server."""
    await delete_record(kv, user, name)


def _infer_hardware(assignment: dict) -> str:
    """Best-effort hardware label for a server assignment (display only)."""
    accelerator = str(assignment.get("accelerator") or "").upper()
    if accelerator == "T4":
        return "t4"
    variant = assignment.get("variant")
    if isinstance(variant, int) and variant in _VARIANT_HARDWARE:
        return _VARIANT_HARDWARE[variant]
    if accelerator and accelerator != "NONE":
        return f"other:{accelerator.lower()}"
    return "cpu"


async def _probe_kernel_id(record: dict) -> str | None:
    """The live kernel id for a VM: prefer the stored one, else the first live.

    None when the VM has no kernels (or the probe failed — recovery is
    best-effort); a mismatch against the stored id clears session_id so the
    next exec starts a clean Jupyter session against the new kernel.
    """
    try:
        ids = await kernel.list_kernels(record["url"], record["token"])
    except Exception:
        return record.get("kernel_id")
    if not ids:
        return None
    stored = record.get("kernel_id")
    return stored if stored in ids else ids[0]


async def recover_sessions(kv, user, adopt: bool = False) -> dict:
    """Reconcile local records against live server assignments.

    Surviving records get fresh proxy tokens and a re-attached kernel_id;
    records whose endpoint vanished server-side are pruned. Server assignments
    with no local record are reported as ``untracked`` — and adopted (new
    auto-named records) only when ``adopt`` is true, so discovery never
    surprises the client.
    """
    assignments = await control.list_assignments(user.access_token)
    server: dict[str, dict] = {}
    for assignment in assignments:
        endpoint = assignment.get("endpoint")
        if endpoint:
            server[endpoint] = assignment

    local = await store.load_sessions(kv, user.user_id)
    recovered: list[dict] = []
    pruned: list[str] = []
    for name in list(local.keys()):
        record = local[name]
        endpoint = record.get("endpoint")
        assignment = server.pop(endpoint, None) if endpoint else None
        if assignment is None:
            del local[name]
            pruned.append(name)
            continue
        proxy = assignment.get("runtimeProxyInfo") or {}
        record["token"] = proxy.get("token", record["token"])
        record["url"] = proxy.get("url", record["url"])
        record["token_expires_at"] = time.time() + int(proxy.get("tokenExpiresInSeconds", 3600))
        old_kernel = record.get("kernel_id")
        kernel_id = await _probe_kernel_id(record)
        if kernel_id != old_kernel:
            record["session_id"] = None
        record["kernel_id"] = kernel_id
        local[name] = record
        recovered.append({"name": name, "endpoint": endpoint,
                          "kernel_active": bool(kernel_id)})

    adopted: list[dict] = []
    untracked: list[str] = []
    for endpoint, assignment in server.items():
        proxy = assignment.get("runtimeProxyInfo") or {}
        if not adopt or not (proxy.get("url") and proxy.get("token")):
            untracked.append(endpoint)
            continue
        name = uuid.uuid4().hex[:6]
        while name in local:
            name = uuid.uuid4().hex[:6]
        record = {
            "name": name,
            "hardware": _infer_hardware(assignment),
            "endpoint": endpoint,
            "url": proxy.get("url"),
            "token": proxy.get("token"),
            "token_expires_at": time.time() + int(proxy.get("tokenExpiresInSeconds", 3600)),
            "kernel_id": None,
            "session_id": None,
            "created_at": time.time(),
        }
        record["kernel_id"] = await _probe_kernel_id(record)
        local[name] = record
        adopted.append({"name": name, "endpoint": endpoint,
                        "hardware": record["hardware"],
                        "kernel_active": bool(record["kernel_id"])})

    await store.save_sessions(kv, user.user_id, local, ttl=store.remaining_ttl(user))
    return {"recovered": recovered, "pruned": pruned,
            "adopted": adopted, "untracked": untracked}