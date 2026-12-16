# tasks.md — Google Colab API

Status: ✅ done · 🚧 in progress · ⬜ not started · ⛔ blocked

## Phase 1 — v1 core

- [✅] T1 Protocol research: verify Python Workers capabilities (fetch, js.WebSocket FFI, asyncio, stdlib), Colab control-plane endpoints, Jupyter DEFAULT wire format, nbh encoding (sources: google-colab-cli repo, jupyter-kernel-client 0.8/0.9 source, Cloudflare docs)
- [✅] T2 Scaffold: pyproject, wrangler.jsonc, .gitignore, spec/plan/tasks
- [✅] T3 `net.py` HTTP seam + XSSI strip
- [✅] T4 `store.py` KV primitives + record helpers (FakeKV-testable)
- [✅] T5 `google_auth.py` OAuth URL/exchange/refresh/tokeninfo
- [✅] T6 `security.py` X-API-Key dependency + auto-refresh UserContext
- [✅] T7 `control.py` assign/list/unassign/ccu with retry+412+reconciliation
- [✅] T8 `sessions.py` resolve/refresh/prune
- [✅] T9 `kernel.py` ColabKernel + Transport seam (JsWebSocketTransport + execute loop + exit codes)
- [✅] T10 `contents.py` file ops with sanitized errors
- [✅] T11 `app.py` routes + error mapping; `main.py` worker entry
- [✅] T12 Unit tests (all seams mocked) — green on CPython
- [✅] T13 `pywrangler dev` local smoke test (/health 200, /auth/url full consent URL + KV state round-trip, bad state 400, missing/invalid key 401, consistent {"error"} shapes) — required `env -u UV_SYSTEM_PYTHON` workaround (see HANDOFF §7)
- [✅] T14 KV namespace created (`986925edd09b48b3b2022b758a5d0626`), wrangler.jsonc patched (token had KV permission — no bump needed)
- [✅] T15 Deployed 2026-12-16: https://google-colab-api.ntwk.workers.dev (version ca38352c, gzip 2.4 MB < 3 MB free-tier limit); /health 200, /sessions 401 verified live
- [✅] T16 Live acceptance run — PASSED end-to-end 2026-12-16 (OAuth/PKCE, t4 session, exec+persistence+sys.exit, files round-trip, install+import, usage, whoami, delete→zero orphans, logout→401). Evidence: HANDOFF §14.
- [✅] T17 Outbound-WS resolution — js.WebSocket/fetch-upgrade are dead ends (header requirement + no bridging, HANDOFF §7); production = raw TCP (cloudflare:sockets) + hand-rolled RFC 6455 in kernel.py, live-verified. Bonus fixes: PKCE for Google, session_id match requirement, parent-matched idle semantics.
- [✅] T24 Cosmetic warm-up prelude (CLI parity: `/content` cwd + IPython exit-warning filter before every exec; warm-up outputs discarded) — 63 tests green, deployed version `68297a5b`; **live-verified 2026-12-16** (T4 `7662ce`: exit_code 3, no warning, zero orphans; HANDOFF §12.0/§14).

## Phase 2 — interactive flows (two-call HTTP design; reference: phase2-reference.md)

- [⛔] T18 ~~Verify ASGI streaming (SSE) through workers.asgi adapter~~ — CANCELLED 2026-12-16: SSE/polling design superseded by the stateless two-call retry pattern (user-approved; phase2-reference.md §1)
- [✅] T25 Phase 2 protocol reference captured from user-pasted CPython v2.0.0 implementation (dontpad `gcolapi`, pad now dead) → `phase2-reference.md`; spec.md + tasks.md revised to two-call design (2026-12-16)
- [✅] T19 `colab_request` + `input_request` interception in `kernel.py` — done 2026-12-16: `execute(on_message=, allow_stdin=)` hook (sees every parsed frame pre-filter, sync/async, errors swallowed) + `send_input_reply`/`send_colab_reply` stdin-channel replies; 6 new tests → 69 green
- [✅] T20 `POST /sessions/{n}/drive-mount` — **LIVE-VERIFIED 2026-12-16**: call 1 → 202 needs_drive_auth + consent URL; user consent; call 2 → 200 mounted; `ls /content/drive/MyDrive` = 6 entries. Live fixes en route: multipart byte-matched to requests + `authuser=0` on POSTs + CLI-faithful dryrun→real-POST (consent grant is account-scoped, not dryrun-token-scoped)
- [✅] T21 `POST /sessions/{n}/auth` — **design A LIVE-VERIFIED 2026-12-16**: two-call disproven → blocked POST + KV polling + `auth/status`/`auth/complete`; ceremony: URL in ~4s → code delivered → **authenticated** (3s) → ADC verified on-VM → zero orphans; deployed `4d424a16`, 93 tests green
- [✅] T26 `POST /sessions/{n}/keep-alive` — done 2026-12-16 (reference §5 steal): best-effort tunnel ping; control fn + route + tests; live-verified in matrix
- [✅] T27 Full live matrix — **25/26 PASS** 2026-12-16 on `4d424a16`: CPU+T4 lifecycle, exec/persistence/sys.exit(no warning), install+import, byte-identical file round-trip, usage/whoami, history (25 events)+ipynb export, keep-alive, T4 GPU (`cuda: True`, Tesla T4 15360 MiB), zero orphans. The 1 "fail" = drive consent grant expiry (fresh 202 by design; feature verified earlier same day)
- [✅] T28 NotebookLM test-suite audit (user-pasted 25-test suite for the reference v4 API) — all 25 mapped vs ours; **14 gap tests added** (validation shapes, 404/410/422/429/502/504 route mappings, drive-mount custom path, vm-auth cancel branch, keep-alive failed, md/txt export); `RequestValidationError` handler added for consistent `{"error"}` 422 shape; **107 tests green**; deployed `262bec88`
- [✅] T22 History journaling + export — done 2026-12-16: `history.py` (byte-bounded KV journal, payload shrinking, converters without nbformat) + `GET /sessions/{n}/history` + `GET /sessions/{n}/history/export?format=`; events wired: session_created/terminated, execution, file_operation, kernel_restart; journal survives session deletion; **LIVE-VERIFIED** (8 events; ipynb 9 cells; jsonl 8 lines)

## Phase 2+ — deferred extras + hardening (user-approved scope, 2026-12-16)

- [✅] T29 Env-var injection on `/exec` (`env` field; repr-escaped `os.environ` prelude; journal records code + env keys only) — **LIVE-VERIFIED 2026-12-16** (env value read back on-VM; persists across execs by kernel nature; journaled code excludes the prelude)
- [✅] T30 `POST /sessions/{n}/execute-notebook` (sequential code cells, one kernel connection, nbformat-shaped outputs, stop_on_error) — **LIVE-VERIFIED 2026-12-16** (2/2 cells, cross-cell variable, outputs attached, execution_count set)
- [✅] T31 `POST /sessions/recover` (reconcile KV vs assignments; token refresh + kernel re-attach probe via `kernel.list_kernels`; prune dead; adopt untracked on request) — **LIVE-VERIFIED 2026-12-16** (live VM recovered with kernel_active=true; adopt/prune/mismatch branches unit-tested)
- [✅] T32 `POST /automation/run` (ephemeral provision→exec→unassign-in-finally; no session record) — **LIVE-VERIFIED 2026-12-16** (one-shot exec on a fresh VM; released with no warning; no session record left)
- [✅] T33 `POST /sessions/{n}/files/upload` streaming raw-body upload (octet-stream, no new runtime dep; 50 MB cap) — **LIVE-VERIFIED 2026-12-16** (10 KiB binary round-trip byte-identical)
- [✅] T34 Logout purge (`store.purge_user` KV prefix sweep; `purged_keys` in response) — **LIVE-VERIFIED 2026-12-16** (purged_keys=2; key 401 after logout)
- [✅] T35 Deploy + bundle-size check + live matrix — deployed `37ed8170`, gzip 2.36 MB < 3 MB; live matrix **13/13 PASS** on a real free CPU VM, zero orphans (HANDOFF §14)
- [✅] T36 Docs finalization (spec/tasks/HANDOFF evidence) — done 2026-12-16

## Phase 3 — accounts, keys, streaming, frontend (user-approved 2026-12-16; spikes verified, HANDOFF §6)

- [✅] T37 D1 schema (`colab-api-accounts` = `17bfccff-…`): accounts / google_creds / api_keys tables (creds stored RAW per user instruction; pw = client-side PBKDF2-600k derived value, server stores HMAC-SHA256(pepper, derived) only) — created via CF API 2026-12-16; live D1 read verified via /auth/login/prep
- [✅] T38 Pepper secret (worker secret `PEPPER`; value file 0600 outside the repo; never logged) + `pepper.py` test seam — uploaded via `pywrangler secret put` 2026-12-16
- [✅] T39 Auth-layer backend: `/auth/token` redesign, `/account/password` migration, `/auth/login/prep` + `/auth/login`, key CRUD, dual-backend security, logout split — 147 tests green; LIVE-verified (user's own site signup + login + key creation; key matrix 16/16 incl. real expiry 401; returning-account key issuance via my OAuth exchange)
- [✅] T40 SSE exec streaming: `kernel.execute(on_output=)` + `POST /sessions/{n}/exec-stream` — unit-tested (event shapes, error events); **LIVE-VERIFIED 2026-12-16 in browser on real CPU VM** (SSE chunks arrived at ~1.2s cadence, rendered incrementally; screenshots/evidence HANDOFF §14)
- [✅] T41 Frontend (same-origin static assets, vanilla JS, no build): auth + password-setup (mandated warning copy) + login views; Colab-like console (sessions, streaming notebook cells, install, drive-mount, files, history, usage); API-key manager; full endpoint explorer — **deployed `d7ff8f02`**; **user live-verified it end-to-end** (signup 15:45:20 → password login 15:45:58 → "Test" key 15:46:11, all via the site UI); **12 Playwright/Chromium screenshots (desktop + mobile for every page) rendered with zero JS errors**, responsive layout verified
- [✅] T42 Unit tests for all of the above → **147 green** (2026-12-16)
- [✅] T43 Deploy (D1 binding live + pepper secret + assets) + live verification incl. user site signup + login + key creation, key matrix 16/16, D1 reads; zero orphans (and full browser QA on second identity 2026-12-16 — T45/T46)
- [✅] T44 Docs: spec.md Phase 3 section, tasks.md, HANDOFF.md (§4/§5/§6/§11/§14) — updated with deploy `d7ff8f02`, 147 tests, Playwright mobile/desktop testing
- [✅] T45 Live browser verification (second identity, Playwright/Chromium, 2026-12-16): site-only 1h flow → password migration → SSE streaming on real CPU VM → T4 GPU `cuda: True` Tesla T4 → files/install/history/export/usage/restart/drive UI → explorer try-it → key create/use/delete-all → wrong-password probes → account deletion releasing 2 VMs + D1/KV cleanup; test account deleted. Evidence: HANDOFF §14; screenshots `site-preview/live/01–08, d01–d35, d26–d29 mobile`
- [✅] T46 Live-QA fixes + redeploy `ab2583ba`: `POST /account/delete` (Static Assets 405 on `/account`), 401 `redirectOn401` inline credential errors, current-key delete sign-out warning, account/login copy accuracy, mobile explorer overflow; 147 unit tests green; all fixes re-verified in browser. Docs updated (spec/HANDOFF/tasks).
- [✅] T47 Screenshot-review fixes + redeploy `10c6fa7f`: console ANSI SGR rendering (no raw escape codes) + `loadFiles()` race guard (no duplicate/blank file list); verified Playwright local stub (ANSI spans, 3 unique rows under rapid switching) + live asset check; 147 unit tests green.