# phase2-reference.md — Protocol reference for Phase 2 interactive flows

Captured 2026-12-16 from a single-file CPython FastAPI "Google Colab High-Performance
Async API Server" v2.0.0 that the user pasted into the session (originally hosted at
https://dontpad.com/gcolapi — the pad now 404s, so this distillation is the only
surviving copy of its protocol knowledge; the full paste is not stored anywhere).

**Status of that code**: NOT portable to this project as-is — it targets CPython
(`requests`, `google-auth`, `google_auth_oauthlib`, `jupyter_kernel_client`,
`nbformat`, threads/`run_in_executor`, local-file history, uvicorn). This project keeps
its own hand-rolled Workers implementations (raw-TCP RFC 6455 kernel transport, PKCE
OAuth, KV store). The reference's value is the **wire-protocol flows** below.
(The OAuth client secret it embeds is the same public installed-app client already in
`src/colabapi/google_auth.py` — deliberately not duplicated here.)

**Constraints that still govern this project** (user, 2026-12-16): free-tier cpu+t4
only (the reference exposes L4/A100/H100/G4/TPU/High-RAM — do NOT port); X-API-Key auth
with server-side KV creds (the reference sends Google credentials incl. refresh_token in
every request body — do NOT port); no client-facing WebSockets/SSE (the reference has a
`/ws/...` exec endpoint — do NOT port); runtime dep = `fastapi` only.

## 1. The two-call retry pattern (replaces polling / Durable Object designs)

Interactive Google flows (Drive mount, VM-side auth) need a browser-consent step from
the user. The reference solves "keep the kernel interaction alive across requests"
without any cross-request state:

1. Call 1 runs the kernel-side flow inside a single long-blocking request (reference
   uses timeout=600 for drive-mount, 300 for auth). A hook on the kernel message loop
   intercepts the interactive request; when browser consent is needed the hook still
   sends a reply so the kernel call does not hang — the kernel-side call then fails
   cleanly and its error appears in outputs. The endpoint returns **HTTP 202** with the
   consent `auth_url`.
2. The user opens the `auth_url` and consents.
3. The client calls the **same endpoint again**. Call 2 re-runs the kernel-side flow;
   this time the server-side prerequisite (credential propagation / auth code) is
   satisfied, so the flow completes and the endpoint returns success.

Workers feasibility: Cloudflare allows **unlimited wall-clock time for I/O-bound Worker
requests** (CPU limit is 30 s default / 5 min max — changelog 2025-03-25 "Higher CPU
Limits"); a request blocked on socket frames burns ~no CPU, so 600 s-class blocking
requests are viable on the free plan. (Confirm empirically during live acceptance.)

## 2. colab_request interception (kernel side)

Colab's kernel sends proprietary `colab_request` messages (Jupyter DEFAULT subprotocol,
plain JSON text frames `{header, parent_header, metadata, content, channel}`).
Drive-ephemeral requests look like:

- `content.request.authType == "dfs_ephemeral"`
- correlation id: `metadata.colab_msg_id`

Reply — sent on the **stdin** channel, `parent_header` set to the colab_request's
`header` (reference helper `_send_colab_reply`):

```json
{"header": {"msg_id": "<new>", ...}, "parent_header": <colab_request's header>,
 "metadata": {}, "channel": "stdin",
 "content": {"value": {"type": "colab_reply", "colab_msg_id": "<colab_msg_id>"}}}
```

(the content message type is `input_reply`; the `value.type == "colab_reply"` marker is
what Colab's drivefs expects.)

For this project: hook point is the frame loop in `kernel.py` (`RawSocketTransport`
sees every frame). Add an optional interceptor callback; normal exec semantics
(parent-matched `execute_reply` + iopub `idle` completion) unchanged. Also surface
`input_request` (stdin-bound prompts) for the vm-auth flow.

## 3. Drive mount (dfs_ephemeral credential propagation)

Kernel-side code:

```python
from google.colab import drive
drive.mount('<mount_path>', force_remount=<bool>)   # default /content/drive
```

Server-side handshake (runs inside the colab_request hook, with the user's Google
session):

- Endpoint: `{COLAB_DOMAIN}/tun/m/credentials-propagation/{endpoint}` where
  `{endpoint}` is the Colab VM endpoint (our stored session record).
- Params: `authuser=0`, `authtype=dfs_ephemeral`, `version=2`, `dryrun=true|false`,
  `propagate=true`, `record=false`.
- Step A — XSRF: `GET` the endpoint (params as above) → XSSI-prefixed JSON body →
  `token` field → send as `x-goog-colab-token` header on the POST. (Our `net.py`
  already strips the XSSI prefix.)
- Step B — dryrun: `POST` with multipart form field `file_id` = `(None, "empty.ipynb")`
  (empty value + filename), params `dryrun=true` →
  - `success: true` → go to Step C.
  - not success → body contains `unauthorized_redirect_uri` = the Drive consent URL the
    user must visit. Send the colab_reply anyway (so drivefs doesn't hang);
    `drive.mount()` then raises a clean error → endpoint returns 202 + auth_url.
- Step C — real propagation: same POST with `dryrun=false` → HTTP 200 = credentials
  propagated. Send colab_reply → `drive.mount()` completes → 200 `mounted`.

Response contract (reference):
- 200 `{status:"mounted", mount_path, outputs}`
- 202 `{status:"needs_drive_auth", auth_url, outputs, message}`
- 500 `{status:"failed", outputs, message}` when the mount errored with no consent URL.

## 4. VM-side GCP auth (auth.authenticate_user)

> **⛔ DISPROVEN LIVE 2026-12-16 — do not implement this flow as written.** (1) The OAuth URL reaches the client only inside the `input_request` **prompt**, never in stream output (the stream-regex capture can never match). (2) The verification code is PKCE/state-bound to the gcloud process instance — a second call's fresh gcloud can never redeem it. (3) The ephemeral path (`USE_AUTH_EPHEM=1`) completes its colab_request handshake against a bare reply in ~2.4s but provisions nothing headless. Evidence + viable alternatives: HANDOFF §7. The OPEN question below is resolved: the answer is NO.

Kernel-side code:

```python
import os
os.environ['USE_AUTH_EPHEM'] = '0'
from google.colab import auth
auth.authenticate_user()
```

- The flow prints an OAuth URL to stdout; the reference captures it with regex
  `https://accounts\.google\.com/o/oauth2/(?:v2/)?auth[^\s"'`<>]+`.
- Two-call: Call 1 (no auth_code): stdin hook returns `""` → `authenticate_user()`
  surfaces an error → endpoint returns 202 `{status:"needs_auth_code", auth_url}`.
  Call 2 (`auth_code` set): stdin hook returns the code → flow completes →
  `{status:"authenticated"}`.
- **OPEN (verify live)**: the reference's changelog claims the code captured from
  call 1's URL is accepted on call 2's *fresh* kernel run (new URL, new state). If
  Google rejects cross-run code reuse, fallbacks: (a) return call 2's fresh URL and ask
  for the code from *that* URL (one extra 202 cycle), or (b) hold the request open
  across the user's consent (last resort; conflicts with fire-and-forget design).

## 5. Other reference items (deferred — not in current Phase 2 scope)

- `GET /tun/m/{endpoint}/keep-alive/` (header `X-Colab-Tunnel: Google`) — idle-reclamation ping.
- `/sessions/recover`: list assignments; `variant`/`machineShape` come back as ints
  (variant 0=DEFAULT, 1=GPU, 2=TPU; shape 0=STANDARD, 1=HIGH_RAM); probe
  `GET {proxy}/api/kernels` for a live kernel_id, create one if absent.
- Browser connect URL: `/notebooks/empty.ipynb?dbu=<urlencoded /tun/m/{endpoint}>#datalabBackendUrl=<host>/tun/m/{endpoint}`.
- Env injection prelude: `import os` + `os.environ['k'] = 'v'` (repr-escaped) before user code.
- execute-notebook: sequential code cells, outputs attached per cell, notebook returned as parsed object.
- kernel_id REQUIRED on execution endpoints in the reference (prevents kernel leaks).
  Our design stores kernel_id per named session server-side — equivalent protection.
- `updated_credentials` passthrough on every response — N/A for us (server-side KV refresh).
- SSH ws url shape: `wss://{host}/colab/ssh?colab-runtime-proxy-token={token}`, pubkey via
  `X-Colab-Ssh-Pubkey` header, ed25519/ecdsa only. (SSH remains out of scope per spec.)

## 6. Deliberate deviations of this project from the reference

| Topic | Reference (CPython v2.0.0) | This project |
|---|---|---|
| Auth | Google creds (incl. refresh_token) in every request body | X-API-Key; creds in KV, server-side auto-refresh |
| Sessions | Client passes url/token/kernel_id per call | Server-side named sessions; kernel_id stored |
| Hardware | cpu/gpu(T4,L4,A100,H100,G4)/tpu/high-ram | cpu + t4 only (free tier, user constraint) |
| Streaming | Client-facing WS endpoint + REST fallback | Synchronous JSON exec only |
| History | Local JSONL files + nbformat export | KV JSONL events; export without nbformat (plain dicts) |
| Kernel transport | jupyter_kernel_client (websocket-client) | Raw TCP + hand-rolled RFC 6455 (`kernel.py`) |