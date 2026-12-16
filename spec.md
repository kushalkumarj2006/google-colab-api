# spec.md — Google Colab API

## Purpose

A multi-tenant REST API that exposes **free-tier** Google Colab runtimes as a service. Users authenticate with their own Google accounts via an interactive consent link, then provision CPU/T4 sessions, execute code on the remote Jupyter kernel (state persists across calls), manage VM files, install packages, and check their compute-unit balance.

Runs on **Cloudflare Python Workers** (FastAPI via the built-in `workers.asgi` connector). Everything is implemented from scratch against Colab's wire protocols — **not** a wrapper around `google-colab-cli`.

Reference protocol knowledge: `../google-colab-cli/` (studied 2026-12-16).

## Non-goals (explicitly excluded)

- **Paid hardware**: no `--high-mem`/Pro shapes, no H100/A100/L4/G4, no TPU. Free tier only: **cpu** (default) and **t4**.
- **No payment endpoints** (`pay`/signup is out).
- No SSH, no browser-handoff URLs, no auto-update system, no history→notebook export (v1).
- Not a single-user tool: every user brings their own Google credentials.

## Authentication

Two distinct layers (never confuse them):

1. **API auth (this service):** users get an `api_key` after a Google OAuth round-trip and send it as `X-API-Key` on every protected route.
2. **Google auth (per user):** the service stores each user's Google OAuth tokens (access + refresh) in KV and auto-refreshes within 5 minutes of expiry. These tokens authorize calls to `colab.research.google.com` on the user's behalf.

### Flow

| Step | Endpoint | Auth | Behavior |
|---|---|---|---|
| 1 | `POST /auth/url` | none | Returns `{auth_url, state}`. User opens `auth_url`, signs in with Google, lands on the cloud-SDK page which displays an authorization code; user copies it. `state` is single-use, TTL 10 min. |
| 2 | `POST /auth/token` `{code, state}` | none | Exchanges code server-side (OAuth2 authorization_code grant, `access_type=offline` so a refresh token is issued), creates the user, returns `{api_key, email}`. |
| 3 | any protected route | `X-API-Key` | Service uses the user's stored Google tokens. |
| — | `GET /auth/whoami` | key | `{email, scope, expires_at}` via Google tokeninfo. |
| — | `DELETE /auth` | key | Best-effort unassign of all the user's sessions, then deletes stored Google creds + API key. VMs may briefly outlive the delete (best-effort only). |

OAuth client: the same **public installed-app client** the Colab CLI bundles (client id `764086051850-...`, redirect `https://sdk.cloud.google.com/applicationdefaultauthcode.html` — registered only to that client). Scopes: `openid`, `userinfo.profile`, `userinfo.email`, `cloud-platform`, `colaboratory`, `drive.file` (drive.file reserved for phase-2 drivemount).

## Hardware

`POST /sessions {"hardware": "cpu"|"t4", "name"?: str}`

| hardware | assign variant | accelerator |
|---|---|---|
| `cpu` (default) | `DEFAULT` | `NONE` |
| `t4` | `GPU` | `T4` |

Unknown hardware → 422. Names: user-supplied (must match `^[A-Za-z0-9_-]{1,32}$`) or auto-generated 6-hex; unique per user (409 on collision).

## Session semantics

- A session = a live Colab VM ("assignment") identified by `endpoint`, with a runtime-proxy `token`/`url`/expiry.
- **Kernel state persists across `exec` calls**: the kernel id is reused; only `restart-kernel` or session deletion resets it. (Kernel vars survive between API calls — the core mental model.)
- Proxy tokens auto-refresh from `GET /tun/m/assignments` when within 5 min of expiry (matched by endpoint); refreshed info is persisted.
- If the endpoint vanished server-side (Colab reclaimed the VM), the local record is pruned and the next call returns 404 `session lost`.
- `GET /sessions` reconciles: prunes locally-dead records, merges server-side liveness.
- `DELETE /sessions/{name}`: unassign server-side first; on failure keep the record and return 502 with a retry hint (never orphan silently).
- `POST /sessions/{name}/restart-kernel`: drops the stored kernel id so the next exec starts a fresh kernel (deviation from the CLI, which restarts in place — the Colab proxy's restart endpoint is unverified; functionally equivalent for users: state is reset).

## Exec semantics

`POST /sessions/{name}/exec {"code": str, "timeout"?: float}` — synchronous JSON.

- `timeout` = **idle** limit in seconds: max silence between kernel messages (default 30, `0` = unlimited). Mirrors the CLI's 2026-10-24 semantics.
- Before the user's code, every exec runs a CLI-equivalent **warm-up** (cwd `/content`, suppresses IPython's "To exit: use…" warning on `sys.exit` runs); warm-up outputs are discarded and never appear in the response.
- Response: `{"outputs": [...], "exit_code": int}`.
- Output shapes:
  - `{"type": "stream", "name": "stdout"|"stderr", "text": str}`
  - `{"type": "result"|"display", "data": {mime: str, ...}}` (e.g. `text/plain`, `image/png` base64)
  - `{"type": "error", "ename": str, "evalue": str, "traceback": [str]}`
- `exit_code` follows CPython `SystemExit` semantics: an error output with `ename == "SystemExit"` contributes `""`/`"None"`/`"0"`→0, integer string→that int, anything else→1; any other error output→1; else 0.
- Idle timeout exceeded → 504 with an actionable message. Kernel dead/restarting → session record pruned, 410 `kernel lost`.
- Kernel creation: `POST {proxy_url}/api/kernels {"name": "python3", "path": null}` (standard Jupyter API, as the CLI's jupyter-kernel-client does); WebSocket to `{proxy_url}/api/kernels/{id}/channels` with token query params + Colab client-agent headers.
- Wire protocol (Colab's DEFAULT subprotocol): plain JSON **text** frames; each frame is `{header, parent_header, metadata, content, channel}`. Completion = `execute_reply` (shell, matching `parent_header.msg_id`) **and** iopub `status: idle`. Foreign/other messages are ignored. Binary frames (comm buffers) are not supported in v1 — logged and skipped.

## Files (Jupyter Contents API on the VM)

| Endpoint | Behavior |
|---|---|
| `GET /sessions/{n}/files?path=content` | Directory listing (JSON from Contents API) |
| `PUT /sessions/{n}/files` `{"path": str, "content_b64": str}` | Upload (base64 for binary safety; parent dirs must exist) |
| `GET /sessions/{n}/files/content?path=...` | Raw download (binary passthrough, correct content-type guess) |
| `DELETE /sessions/{n}/files?path=...` | Delete |

Error messages never include URLs or tokens (proxy-token leak prevention, per the CLI's security rule).

## Install

`POST /sessions/{n}/install {"packages": [str, ...]}` — runs on the kernel: tries `uv pip install --system <pkgs>`, falls back to `python -m pip install <pkgs>`. Package list embedded via `repr()` (safe literal round-trip). Returns exec-style `{outputs, exit_code}`.

## Usage

`GET /usage` → `{current_balance, consumption_rate_hourly, assignments_count}` from `GET /tun/m/ccu-info`.

## Phase 2 (built 2026-12-16 — unit-tested, deployed, live-accepted)

- `POST /sessions/{n}/drive-mount {"path"?: "/content/drive", "force_remount"?: false}` — interactive Drive consent over plain HTTP, **two-call retry** (no WebSockets/SSE/Durable Objects; protocol reference: `phase2-reference.md`). The endpoint runs `drive.mount()` inside a single long-blocking request with a `colab_request` interception hook: the CLI-faithful handshake (GET→XSRF→dryrun→**real POST unconditionally** — the consent grant is account-scoped, not dryrun-token-scoped) either propagates credentials → `200 {status: "mounted", ...}` or returns `202 {status: "needs_drive_auth", auth_url}`; the user consents, then **calls the same endpoint again**. Hard failure → `500 {status: "failed", outputs}`. Consent grants expire — a later mount may return 202 again (by design).
- `POST /sessions/{n}/auth` — VM-side GCP auth via **blocked request + KV polling** (design A; a two-call code round-trip is structurally impossible: the gcloud OAuth URL only appears in an `input_request` prompt and its code is PKCE-bound to that gcloud process — HANDOFF §7). Client contract: (1) `POST /sessions/{n}/auth` blocks up to ~10 min while a hook captures the consent URL to KV and polls for the code; (2) `GET /sessions/{n}/auth/status` → `{status: "awaiting_code", auth_url}`; (3) the user visits the URL and copies the verification code; (4) `POST /sessions/{n}/auth/complete {"code"}` deposits it; (5) the blocked request returns `{status: "authenticated"|"failed", outputs}`.
- `POST /sessions/{n}/keep-alive` — best-effort tunnel ping (`/tun/m/{endpoint}/keep-alive/`) against idle reclamation → `{status: "ok"|"failed"}`.
> **Status 2026-12-16:** drive-mount LIVE-VERIFIED end-to-end (202 → consent → 200 mounted + MyDrive listing). Full live matrix 25/26 PASS on deployed `4d424a16` (the single "fail" = an expired drive consent grant → fresh 202, by design). vm-auth design A **LIVE-VERIFIED** (ceremony: authenticated + ADC on-VM + zero orphans). No client-facing streaming endpoint exists — user constraint: synchronous JSON exec, WebSockets only inside `kernel.py`.
- History journaling: `GET /sessions/{n}/history` returns the per-session event journal (KV, byte-bounded, survives session deletion); `GET /sessions/{n}/history/export?format=ipynb|jsonl|md|txt` downloads it (notebook built as plain dicts — no nbformat dependency). Events: session_created/terminated, execution (code+outputs+exit_code), file_operation, kernel_restart. Secrets are never journaled.

## Phase 2+ (built 2026-12-16 — deferred extras + hardening)

- `POST /sessions/{n}/exec` gained `"env": {str: str}` — `os.environ` assignments (repr-escaped) are prepended to the executed code. The history journal records the user's code plus env **keys only** (values may be secrets).
- `POST /sessions/{n}/execute-notebook {"notebook": ipynb-dict, "timeout"?: float, "stop_on_error"?: true}` — code cells execute sequentially on ONE kernel connection (markdown/raw cells pass through); returned notebook carries nbformat-shaped outputs + `execution_count` per executed cell; `stop_on_error` halts at the first error output (Colab-UI semantics). One history `execution` event per cell.
- `POST /sessions/recover {"adopt"?: false}` — reconciles KV records against live `GET /tun/m/assignments`: surviving records get fresh proxy tokens + kernel re-attach (`GET {proxy}/api/kernels` probe; a changed kernel id clears `session_id`); vanished endpoints are pruned; untracked server VMs are listed (and adopted under auto-generated names with inferred hardware only when `adopt: true`).
- `POST /automation/run {"code": str, "hardware"?: "cpu"|"t4", "timeout"?: float}` — ephemeral one-shot: provision → exec → **always** unassign in `finally` (even on kernel failure). No session record is kept; quota/auth failures propagate before any VM exists.
- `POST /sessions/{n}/files/upload?path=...` — streaming raw-body upload (`Content-Type: application/octet-stream`; the body IS the file bytes; `curl --data-binary @file`). No client-side JSON/base64 wrapping; the Worker forwards to the Jupyter Contents API as one base64 PUT (Colab-side limits still apply; 50 MB defensive cap → 413). Raw-body instead of multipart/form-data keeps the runtime dependency fastapi-only (multipart parsing needs python-multipart).
- Logout hardening: `DELETE /auth` now purges **every** `user:{id}:*` KV key (creds, sessions, history journals, pending auth flows) via a paginated KV prefix listing; the response reports `purged_keys`. History TTL was deliberately NOT added (the journal is designed to survive session deletion); the KV last-write-wins race stays accepted (Durable Object remains the upgrade path); CORS stays off by design.

> **Status 2026-12-16:** Phase 2+ SHIPPED — deployed `37ed8170` (gzip 2.36 MB); **126 unit tests green**; live matrix **13/13 PASS** on a real free CPU VM (env injection + persistence, notebook execution, streaming upload round-trip, recover kernel re-attach, automation/run release, logout purge + key revocation), zero orphans.

## Phase 3 (built 2026-12-16 — accounts, keys, streaming, frontend)

- **Accounts (D1):** permanent accounts live in `colab-api-accounts` (tables `accounts`, `google_creds`, `api_keys`). Google credentials are stored **raw** (no encoding/encryption layer — user instruction; never logged). Passwords: the browser derives the secret (Web Crypto PBKDF2-HMAC-SHA256, 600k iterations); the server stores the salt + `HMAC-SHA256(PEPPER secret, derived)` only — plaintext and derived values never reach storage. A server-side KDF is impossible on free-tier Workers (10 ms CPU/request — measured), hence client-side.
- **Two credential classes, one `X-API-Key` header:** `gca_…` = API key (D1; permanent accounts only; per-key optional expiration enforced at auth; `last_used_at` tracked; stored as SHA-256 hashes, shown once at creation). `gcs_…` = site token (KV; **site-only identities: hard 1-hour expiry on everything — creds, sessions, history — anchored at creation, TTL never slides**). API keys require an account (user mandate): site-only identities get no keys.
- **Auth endpoints:** `POST /auth/url` + `POST /auth/token` (new identity → site-only pending w/ `requires_password`; known email → issues a key — Google OAuth proves ownership), `POST /auth/login/prep` (enumeration-safe KDF params) + `POST /auth/login` (email + derived → key; refreshes stale Google creds via the stored refresh token), `POST /account/password` (site-only → D1 migration; sessions/history lose their TTL), `GET/POST /account/keys`, `DELETE /account/keys/{id}`, `POST /account/delete` (password-verified destruction; NOT `DELETE /account` — Static Assets owns clean URL `/account` and returns 405 for non-GET), `DELETE /auth` (account: revoke presented key, keep account; site-only: wipe all), `GET /auth/whoami` (+ `account`, `account_expires_at`).
- **SSE streaming exec:** `POST /sessions/{n}/exec-stream` — same request shape as `/exec`; events `{type: started|output|done|error}`; outputs stream as the kernel produces them (`kernel.execute(on_output=)`); 15 s keep-alive comments; post-start failures are error EVENTS. Chosen over WebSockets (inbound WS works on Workers too — proven — but SSE is unidirectional, simpler, stateless, and keeps WebSockets kernel-internal).
- **Frontend:** same-origin Workers Static Assets (`public/`, vanilla JS, no build, no CORS): Google sign-in + code paste, password setup (with the mandated warning: skipping = credentials not saved in the database, no session longer than 1 hour), email+password login, Colab-like console (CPU/T4 sessions, streaming notebook cells, install, drive-mount, files, history + ipynb export, usage), API-key manager, full endpoint explorer with try-it.
- **Latent fix:** refresh responses that omit `refresh_token` (Google only sends it on first issuance) now PRESERVE the stored one (KV + D1 paths) — v1 would have destroyed it on the first auto-refresh.

> **Status 2026-12-16 (final):** Phase 3 SHIPPED + live browser-verified — deployed `10c6fa7f` (gzip 2.36 MB; KV + D1 + PEPPER secret); **147 unit tests green**. Live browser QA on a second Google identity (`kushalkumarj38@gmail.com`, test account deleted after): site-only 1h path + TTL banner/locked keys; password migration; SSE exec streaming on real CPU VM (chunks ~1.2s apart); T4 `cuda: True` Tesla T4; full console (files 1 KiB byte-identical, install six, history/export/usage, kernel restart, drive-mount consent UI), explorer try-it, key create/use/delete-all, wrong-password inline UX, account deletion releasing 2 live VMs with D1/KV cleanup; mobile 390px zero overflow; screenshots `site-preview/live/`. Fixes found live: destructive route renamed to `POST /account/delete` (Static Assets 405 on `/account`), `redirectOn401` for credential checks, current-key delete sign-out warning, account/login copy, mobile explorer grid. Earlier same-day baseline: user site signup + login + key creation; key matrix 16/16 live.

## Acceptance criteria (v1)

1. `POST /auth/url` + `POST /auth/token` complete a real Google login and issue a working API key. (needs a human for the browser step)
2. `POST /sessions {"hardware":"t4"}` provisions a free-tier VM; `GET /sessions` lists it; `DELETE` releases it (verified server-side: no orphans).
3. `POST .../exec` runs code; a variable defined in one call is readable in the next (kernel persistence); `sys.exit(3)` → `exit_code: 3`; a plot's `image/png` comes back base64.
4. File upload → download round-trips byte-identical; `ls` shows it.
5. `install` puts a package on the VM importable by a later `exec`.
6. `GET /usage` returns the user's CCU numbers.
7. Unit test suite passes on CPython (all Colab/WS/KV seams mocked); `pywrangler dev` smoke test passes locally.
8. No secret (API key, Google token, proxy token) ever appears in a log line or error message.