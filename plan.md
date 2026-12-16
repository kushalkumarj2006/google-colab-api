# plan.md — Google Colab API (technical approach)

## Runtime

- **Cloudflare Python Workers** (GA 2026-09-21): CPython→WASM via Pyodide in the Workers runtime. FastAPI runs through the built-in ASGI connector: `from workers import asgi; Default = asgi.entrypoint(app)`. wrangler flag `python_workers` required.
- **No threads** (`threading`/`multiprocessing` unavailable) → everything async. `asyncio` primitives work (the ASGI adapter itself uses `asyncio.Event/Queue/create_task`).
- **HTTP out**: `workers.fetch()` (returns `workers.Response`: `.status`, `.text()`, `.json()`). Single seam: `colabapi/net.py::http_request` — every module goes through it; tests monkeypatch it.
- **WebSocket out**: no Python WS client exists in the `workers` SDK; use the platform FFI `from js import WebSocket` (the SDK's own `asgi.py` uses `js.WebSocketPair`, proving JS Runtime APIs are reachable from Python). Transport seam in `kernel.py` (`JsWebSocketTransport` vs test `MockTransport`).
- **Storage**: KV namespace `COLAB_KV` (binding via `workers.env`). Keys:
  - `apikey:{key}` → `{user_id, email, created}`
  - `user:{uid}:google` → `{access_token, expires_at(epoch), refresh_token, scope}`
  - `user:{uid}:sessions` → `{name: session_record}` (single blob per user; read-modify-write under no lock — concurrency caveat below)
  - `user:{uid}:pending:{state}` → `{created}` TTL 600s
  - KV is eventually consistent; for v1 scale that's acceptable. Upgrade path: a Durable Object per user serializes session mutations.
- **API keys**: `gca_` + `secrets.token_urlsafe(24)`. Sent as `X-API-Key`.
- **Ephemeral FS** exists but is isolate-scoped — never used for state.

## Module map (`src/`)

```
main.py                  worker entry: create_app() + asgi.entrypoint
colabapi/
  net.py                 http seam (workers.fetch wrapper), XSSI strip, HttpError
  models.py              pydantic request models
  store.py               KV primitives + get_kv() seam + key/creds/session record helpers
  google_auth.py         OAuth URL build, code exchange, refresh, tokeninfo (public client constants)
  security.py            X-API-Key dependency → UserContext (loads creds, auto-refresh <5min)
  control.py             Colab control plane: nbh(), assign (GET→POST XSRF, retry/backoff/412),
                         list_assignments, unassign, ccu_info
  sessions.py            resolve_session (auto-pick unique), token refresh from assignments, prune
  kernel.py              ColabKernel: ensure_kernel (POST /api/kernels), ws_url, execute loop,
                         output normalization, SystemExit exit codes; Transport protocol
  contents.py            ContentsClient: list/upload/download/rm, sanitized errors
  app.py                 create_app(): FastAPI routes + ApiError exception handler
tests/                   CPython unit tests; FakeKV + monkeypatched net/http seams + MockTransport
```

## Protocol details (verified against google-colab-cli source + jupyter-kernel-client 0.8/0.9)

### Control plane (`https://colab.research.google.com`, Bearer = user's Google access token)

- Headers: `Authorization: Bearer <tok>`, `Accept: application/json`, `X-Colab-Client-Agent: colab-api`; `authuser=0` query param on all tunnel-API calls.
- Responses carry the XSSI prefix `)]}'\n` — strip before JSON parse.
- **assign**: `GET /tun/m/assign?nbh=<44>&variant=<V>&accelerator=<A>` → either an existing `Assignment` (`endpoint` + `runtimeProxyInfo` → return as-is) or `{token: <xsrf>}` → `POST` same URL with `X-Goog-Colab-Token: <xsrf>`.
  - `nbh` = `str(uuid4).replace("-", "_")` + `"." * 8` (44 chars, right-padded).
  - Retries: 502/503/504 + network OSError → backoff `5s * 2^attempt`, 2 retries; the loop re-GETs first each attempt (reconciles an uncertain POST — no double-provision). 412 → `QuotaError` (HTTP 429 to our client).
- **unassign**: `GET /tun/m/unassign/{endpoint}` → `{token}` → `POST` same URL with XSRF header.
- **list**: `GET /tun/m/assignments` → `{assignments: [{endpoint, accelerator, variant, machineShape, runtimeProxyInfo{token, tokenExpiresInSeconds, url}}]}`.
- **usage**: `GET /tun/m/ccu-info` → `{currentBalance, consumptionRateHourly, assignmentsCount}`.
- Proxy token expiry is relative (`tokenExpiresInSeconds`) → `expires_at = now + seconds` computed at receipt.

### Kernel (runtime-proxy `url` + `token` from the session record)

- Create: `POST {url}/api/kernels` JSON `{"name": "python3", "path": null}` (+ `token` query param, `X-Colab-Runtime-Proxy-Token` + `X-Colab-Client-Agent` headers) → `{"id": ...}`.
- Connect: `wss` (from `https`) `{url}/api/kernels/{id}/channels?session_id=<uuid>&token=<tok>&colab-runtime-proxy-token=<tok>` (both token param names sent; server picks what it knows — mirrors what the CLI's library sends). No subprotocol (Colab uses the DEFAULT one).
- Frames: JSON text; `{header: {msg_id, msg_type, username, session, date, version}, parent_header, metadata, content, channel}`.
- `execute_request` content: `{code, silent: false, store_history: true, user_expressions: {}, allow_stdin: false, stop_on_error: true}` on `shell`.
- Completion: iopub `status: idle` AND shell `execute_reply` with matching parent msg_id. `status: dead|restarting` → `KernelLostError`. Idle-timeout → `KernelTimeout` (504).
- If reply says `status: error` but no error output was streamed, synthesize one (CLI behavior) so exit codes work.

### Colab protocol deviations (phase 2 only)

- `colab_request` messages on iopub (drivefs credential propagation) and `input_reply` wrapping `colab_reply` on stdin. The kernel transport exposes an optional `on_message` interceptor for this; drivemount/vm-auth routes are phase 2.

## Key decisions & why

1. **From-scratch, no `google-auth`/`jupyter-kernel-client` deps**: they need CPython networking/threads/crypto unavailable in Pyodide; the user explicitly asked for from-scratch. Only runtime dep: `fastapi`.
2. **Copy-paste OAuth (no redirect server)**: the bundled public client's only registered redirect is the cloud-SDK code-display page; a real redirect flow would require users to register their own OAuth client. Copy-paste works for every user with zero setup. (Redirect-flow upgrade path documented in spec.)
3. **Sync JSON exec, not streaming**: agreed with user; simpler, agent-friendly. SSE reserved for phase-2 interactive flows.
4. **KV over D1/Durable Objects**: zero-setup, enough for v1; DO is the documented upgrade path when per-user concurrency matters.
5. **Single sessions blob per user** instead of per-session keys: fewer KV round-trips per request; conflicts are last-write-wins (documented caveat).
6. **`restart-kernel` = drop kernel id**: avoids depending on an unverified restart endpoint; user-visible effect identical (fresh kernel state).
7. **WebSocket used ONLY in `kernel.py`** (user constraint 2026-12-16): Colab exposes kernels exclusively via the Jupyter WS protocol — there is no HTTP exec path — so it is *necessary* there and nowhere else. Auth/sessions/files/install/usage are pure HTTP; phase-2 interactive flows use HTTP polling, not SSE/WS.
8. **Completely free tier only** (user constraint): cpu + t4, no payment/card-verification paths anywhere, no rate limiting (user constraint). KV is the sole datastore for API keys and Google credentials (user constraint).

## Risks & mitigations

| Risk | Impact | Mitigation |
|---|---|---|
| Outbound `js.WebSocket` from Python Workers unverified against live Colab | exec/files blocked | Transport seam isolates it; live smoke test is acceptance criterion #2-3; fallback: raw TCP socket syscalls (GA added them) + hand-rolled WS framing |
| `/api/kernels` create/WS param acceptance by Colab proxy unverified | kernel creation fails | Mirrors exactly what the CLI's library sends; live test early; log full (redacted) response on failure |
| KV eventual consistency (read-after-write) | rare stale session reads | Acceptable v1; DO upgrade path |
| Long exec holds one HTTP request | client timeouts >5min | idle timeout default 30s; documented |
| Base64 uploads in JSON body | large-file limits | v1 limit noted; phase-2: R2 presigned or chunked upload |
| Secrets in KV | token theft via KV breach | Cloudflare encrypts at rest; keys 0600-equivalent (no local files); strict redaction rule in all error paths + tests |

## Testing strategy

- **Unit (CPython, `pytest`)**: FakeKV; `net.http_request` monkeypatched with scripted responses; `MockTransport` for kernel frames. Covers: nbh format, XSRF assign flow + retry/412 reconciliation, unassign, output normalization, SystemExit matrix, idle timeout, kernel-gone, sanitized errors (assert no token/URL substrings), OAuth URL/body construction, API-key auth matrix, session resolve/refresh/prune, route-level 401/404/409/429 mappings.
- **Local runtime (`pywrangler dev`)**: boot the real worker, hit `/health`, `/auth/url`, 401 paths — verifies ASGI adapter, KV binding, module imports, Pyodide compatibility.
- **Live (needs human Google login + allocates real free-tier VMs)**: full acceptance-criteria run from spec.md; always end with `GET /sessions` empty (no orphan VMs).