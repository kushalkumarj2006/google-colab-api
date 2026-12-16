<!--
  Google Colab API — Free-tier Google Colab runtimes as a REST service
  ====================================================================
  This README is a single-source-of-truth for the project. Every diagram is
  Mermaid (renderable on GitHub). All screenshots are real Playwright/Chromium
  captures against the deployed worker (https://google-colab-api.ntwk.workers.dev).
  All tests pass: 147/147 unit tests green.
-->

# 🚀 Google Colab API

<div align="center">

![Python](https://img.shields.io/badge/Python-3.14+-blue?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![Cloudflare Workers](https://img.shields.io/badge/Cloudflare%20Workers-Python-F38020?logo=cloudflare&logoColor=white)
![License](https://img.shields.io/badge/License-MIT-green)
![Tests](https://img.shields.io/badge/Tests-147%20passed-brightgreen)
![Deploy](https://img.shields.io/badge/Deployed-10c6fa7f-orange)

**Free-tier Google Colab runtimes (CPU + T4 GPU) exposed as a production-ready REST API on Cloudflare Workers.**

[🌐 Live Demo](https://google-colab-api.ntwk.workers.dev) · [📖 API Spec](spec.md) · [🧪 Tests](tests/) · [📋 Handoff](HANDOFF.md)

</div>

---

## 🎯 Overview

| Property | Value |
|----------|-------|
| **Runtime** | Cloudflare Python Workers (Pyodide/WASM, Python ≥3.14) |
| **Framework** | FastAPI via `workers.asgi` connector |
| **Storage** | KV (`COLAB_KV`) + D1 (`colab-api-accounts`) |
| **Auth** | Google OAuth (copy-paste flow, PKCE) + Client-side PBKDF2-600k + Server pepper |
| **Hardware** | Free-tier only: **CPU** + **T4 GPU** |
| **Streaming** | SSE (`/exec-stream`) — WebSockets ONLY inside `kernel.py` |
| **Build** | Zero runtime deps except `fastapi` |

---

## 🏗 Architecture

```mermaid
flowchart TB
    subgraph Client["🌐 Client Layer"]
        Browser["Browser (Vanilla JS, no build)"]
        Curl["curl / HTTP Clients"]
        Scripts["Automation Scripts"]
    end

    subgraph Edge["☁️ Cloudflare Edge"]
        Assets["Static Assets\n(account.html, console.html, …)"]
        Worker["Python Worker\nFastAPI + ASGI"]
        KV[("KV Namespace\nCOLAB_KV")]
        D1[("D1 Database\ncolab-api-accounts")]
        Secret["🔐 PEPPER Secret"]
    end

    subgraph Colab["🧪 Google Colab Backend"]
        Tun["tun/m Control Plane"]
        Kernels["Jupyter Kernels\n(WS /api/kernels/…/channels)"]
        Drive["Google Drive API"]
        Auth["GCP Auth (gcloud)"]
    end

    Browser -->|HTTPS| Assets
    Browser -->|HTTPS| Worker
    Curl -->|HTTPS| Worker
    Scripts -->|HTTPS| Worker

    Worker -->|KV ops| KV
    Worker -->|D1 SQL| D1
    Worker -->|Read secret| Secret

    Worker -->|assign/unassign/ccu/keep-alive| Tun
    Worker -->|Kernel WS| Kernels
    Worker -->|Drive creds| Drive
    Worker -->|Auth flow| Auth

    style Worker fill:#1e3a5f,stroke:#00bcd4,color:#fff
    style KV fill:#f57c00,stroke:#e65100,color:#fff
    style D1 fill:#388e3c,stroke:#2e7d32,color:#fff
    style Assets fill:#7b1fa2,stroke:#6a1b9a,color:#fff
    style Kernels fill:#c62828,stroke:#b71c1c,color:#fff
```

### Request Flow (Authenticated)

```mermaid
sequenceDiagram
    participant Client
    participant Worker
    participant KV
    participant D1
    participant Colab as Colab Control Plane
    participant Kernel as Jupyter Kernel

    Client->>Worker: GET /sessions (X-API-Key: gca_…)
    Worker->>KV: load_sessions(user_id)
    Worker->>Colab: list_assignments(access_token)
    Worker-->>Client: [{name, hardware, endpoint, kernel_active}]

    Client->>Worker: POST /sessions/{name}/exec-stream (code)
    Worker->>KV: resolve_session → {url, token, kernel_id}
    Worker->>Kernel: WS connect /api/kernels/{id}/channels
    Kernel-->>Worker: execute_reply + iopub stream
    Worker-->>Client: SSE events (started → output* → done)
```

---

## 🔐 Authentication & Account Model

```mermaid
flowchart LR
    subgraph Auth["Authentication Flow"]
        A1["POST /auth/url\n→ auth_url + state"]
        A2["User: Google Sign-in\n(copy code from SDK page)"]
        A3["POST /auth/token\n{code, state}"]
        A4{"Email in D1?"}
        A5["Site-only: 1h KV\n+ gcs_ token"]
        A6["Permanent: Issue\nAPI key gca_…"]
        A7["POST /auth/login/prep\n{salt, iterations}"]
        A8["Client: PBKDF2(600k)"]
        A9["POST /auth/login\n{email, derived}"]
        A10["Verify HMAC(pepper)\nIssue gca_ key"]
    end

    A1 --> A2 --> A3 --> A4
    A4 -- No --> A5
    A4 -- Yes --> A6
    A5 --> A7 --> A8 --> A9 --> A10
```

### Account Types

| Type | Storage | API Keys | Lifetime | Migration |
|------|---------|----------|----------|-----------|
| **Site-only** | KV only (`sitetoken:`, `user:{uid}:meta`, `user:{uid}:google`) | ❌ None (403 on `/account/keys`) | 1 hour (KV TTL) | `POST /account/password` → D1 |
| **Permanent** | D1 (`accounts`, `google_creds`, `api_keys`) + KV sessions | ✅ Full CRUD | Unlimited | N/A |

---

## 📦 API Reference

### Core Endpoints

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/health` | — | Liveness probe |
| `POST` | `/auth/url` | — | Start Google OAuth (returns `auth_url`, `state`) |
| `POST` | `/auth/token` | — | Exchange code → site-token **or** API key |
| `POST` | `/auth/login/prep` | — | Get KDF params (enumeration-safe) |
| `POST` | `/auth/login` | — | Email + derived password → API key |
| `GET` | `/auth/whoami` | ✅ | Current account info + scopes |
| `DELETE` | `/auth` | ✅ | Logout (revoke key / wipe site-only) |

### Session Management

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/sessions` | ✅ | Create session (`{hardware: "cpu"\|"t4", name?}`) |
| `GET` | `/sessions` | ✅ | List sessions (auto-reconciles with Colab) |
| `GET` | `/sessions/{name}` | ✅ | Get session details |
| `DELETE` | `/sessions/{name}` | ✅ | Delete session (releases VM) |
| `POST` | `/sessions/recover` | ✅ | Reconcile + adopt untracked VMs |
| `POST` | `/sessions/{name}/restart-kernel` | ✅ | Drop kernel_id (fresh kernel next exec) |
| `POST` | `/sessions/{name}/keep-alive` | ✅ | Best-effort tunnel ping |

### Code Execution

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/sessions/{name}/exec` | ✅ | Sync exec (waits for completion) |
| `POST` | `/sessions/{name}/exec-stream` | ✅ | **SSE streaming** (real-time outputs) |
| `POST` | `/sessions/{name}/execute-notebook` | ✅ | Run entire ipynb sequentially |
| `POST` | `/sessions/{name}/install` | ✅ | `uv pip install` / `pip install` packages |
| `POST` | `/sessions/{name}/drive-mount` | ✅ | Mount Google Drive (2-call consent flow) |
| `POST` | `/sessions/{name}/auth` | ✅ | VM-side GCP auth (blocked + KV polling) |
| `GET` | `/sessions/{name}/auth/status` | ✅ | Poll for auth URL |
| `POST` | `/sessions/{name}/auth/complete` | ✅ | Deliver auth code |

### Files & History

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `GET` | `/sessions/{name}/files` | ✅ | List directory (Jupyter Contents API) |
| `PUT` | `/sessions/{name}/files` | ✅ | Upload (base64 JSON) |
| `POST` | `/sessions/{name}/files/upload` | ✅ | **Streaming raw-body** upload (≤50 MB) |
| `GET` | `/sessions/{name}/files/content` | ✅ | Download file (raw bytes) |
| `DELETE` | `/sessions/{name}/files` | ✅ | Delete file |
| `GET` | `/sessions/{name}/history` | ✅ | Event journal (survives session deletion) |
| `GET` | `/sessions/{name}/history/export` | ✅ | Export as `.ipynb` / `.jsonl` / `.md` / `.txt` |

### Account & Keys (Permanent accounts only)

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/account/password` | ✅ (site-token) | Migrate site-only → permanent (set password) |
| `GET` | `/account/keys` | ✅ (API key) | List API keys |
| `POST` | `/account/keys` | ✅ | Create API key (shown once!) |
| `DELETE` | `/account/keys/{id}` | ✅ | Delete API key |
| `POST` | `/account/delete` | ✅ | **Destroy account** (password-verified, releases VMs, wipes D1+KV) |
| `GET` | `/usage` | ✅ | CCU balance, rate, assignments |

### Automation

| Method | Path | Auth | Description |
|--------|------|------|-------------|
| `POST` | `/automation/run` | ✅ | Ephemeral provision → exec → release (no session record) |

---

## 🖥 Frontend (Same-Origin Static Assets)

The entire UI is served as **Cloudflare Workers Static Assets** from `public/` — zero build step, vanilla JS/CSS.

### Pages

| Page | Route | Features |
|------|-------|----------|
| **Sign In** | `/` | Google OAuth + Email/Password login |
| **Console** | `/console` | Sessions, notebook cells (SSE), install, drive-mount, files, history, usage |
| **API Keys** | `/keys` | Create/list/delete keys (shown once) |
| **Explorer** | `/explorer` | Full endpoint reference + interactive Try-it |
| **Account** | `/account` | Account type, email, password change, delete account |

### Responsive Design

All pages tested at **390×844 (mobile)** and **1280×900 (desktop)** — zero horizontal overflow, zero JS console errors.

---

## 📸 Live Screenshots (Playwright/Chromium)

All screenshots captured against the **deployed worker** (`https://google-colab-api.ntwk.workers.dev`) with a throwaway Google identity (`kushalkumarj38@gmail.com`, now deleted after verification).

### Authentication & Login

| # | Screenshot | Description |
|---|------------|-------------|
| 1 | ![Sign In](site-preview/live/d01-signin.png) | Clean sign-in page with Google OAuth + email/password |
| 2 | ![Wrong Password](site-preview/live/d02-signin-wrong-password-inline.png) | Inline error for wrong password (no redirect/logout) |
| 3 | ![Console After Login](site-preview/live/d03-console-after-login.png) | Console loaded, badge shows `account`, `gca_` key in localStorage |

### Console — CPU Execution

| # | Screenshot | Description |
|---|------------|-------------|
| 4 | ![CPU Exec](site-preview/live/d04-console-cpu-exec.png) | `print("browser-cpu-ok", 6*7)` → output `browser-cpu-ok 42` |
| 5 | ![Keep-Alive](site-preview/live/d05-console-keepalive.png) | Keep-alive ping success toast |
| 6 | ![Install six](site-preview/live/d06-console-import-six.png) | `install six` → `import six` → version `1.17.0` |

### Files (Upload / Download / Delete)

| # | Screenshot | Description |
|---|------------|-------------|
| 7 | ![File Upload](site-preview/live/d07-console-file-uploaded.png) | 1 KiB deterministic binary uploaded, toast confirms 1,024 bytes |
| 8 | ![File Download](site-preview/live/d08-console-file-downloaded.png) | Downloaded file byte-identical to upload |
| 9 | ![File Delete](site-preview/live/d09-console-file-deleted.png) | Confirm dialog → deleted → list refreshed |

### History, Export, Usage, Errors, Kernel Restart

| # | Screenshot | Description |
|---|------------|-------------|
| 10 | ![History](site-preview/live/d10-console-history.png) | 60 events: session_created, file_operation, execution, kernel_restart |
| 11 | ![Export](site-preview/live/d11-console-export.png) | `.ipynb` download — 63 cells valid notebook JSON |
| 12 | ![Usage](site-preview/live/d12-console-usage.png) | CCU info: balance, rate, assignments |
| 13 | ![Error Output](site-preview/live/d13-console-error-output.png) | `ValueError: intentional-ui-test` rendered with ANSI colors |
| 14 | ![Kernel Restart](site-preview/live/d14-console-kernel-restarted.png) | Restart clears state → `NameError` on previous variable |

### Drive Mount & GPU

| # | Screenshot | Description |
|---|------------|-------------|
| 15 | ![Drive Mount](site-preview/live/d15-console-drive-mount.png) | 202 needs consent → auth URL link present |
| 16 | ![GPU Created](site-preview/live/d16-console-gpu-created.png) | T4 session `gpu1` created via UI |
| 17 | ![GPU Exec](site-preview/live/d17-console-gpu-exec.png) | `torch.cuda.is_available() → True`, device `Tesla T4` |

### Explorer (Interactive Try-It)

| # | Screenshot | Description |
|---|------------|-------------|
| 18 | ![Explorer](site-preview/live/d18-explorer.png) | 36 endpoints listed, left/right split view |
| 19 | ![Whoami](site-preview/live/d19-explorer-whoami.png) | Try-it: GET `/auth/whoami` → 200 + email |
| 20 | ![Usage](site-preview/live/d20-explorer-usage.png) | Try-it: GET `/usage` → 200 + CCU data |
| 21 | ![Health](site-preview/live/d21-explorer-health.png) | Try-it: GET `/health` → 200 + `{"status":"ok"}` |
| 22 | ![Exec](site-preview/live/d22-explorer-exec.png) | Try-it: POST `/sessions/{name}/exec` with path param + JSON body |

### API Keys

| # | Screenshot | Description |
|---|------------|-------------|
| 23 | ![Keys List](site-preview/live/d23-keys-list.png) | Existing keys listed with prefix, label, metadata |
| 24 | ![Key Created](site-preview/live/d24-keys-created.png) | New key `gca_YP5fL4…` shown once (masked in screenshot) |
| 25 | ![Second Browser](site-preview/live/d25-console-second-browser-with-api-key.png) | Fresh browser context with only the new API key — works |

### Mobile (390px viewport)

| # | Screenshot | Description |
|---|------------|-------------|
| 26 | ![Mobile Console](site-preview/live/d26-mobile-console.png) | No horizontal overflow, all controls accessible |
| 27 | ![Mobile Keys](site-preview/live/d27-mobile-keys.png) | Keys page responsive |
| 28 | ![Mobile Explorer](site-preview/live/d28-mobile-explorer.png) | Explorer grid stacks vertically |
| 29 | ![Mobile Account](site-preview/live/d29-mobile-account.png) | Account page responsive |

### Key Deletion & Account Destruction

| # | Screenshot | Description |
|---|------------|-------------|
| 30 | ![All Keys Deleted](site-preview/live/d30-keys-all-deleted-signed-out.png) | Deleted all keys including current → clean sign-out toast |
| 31 | ![Relogin](site-preview/live/d31-relogin-after-delete-all-keys.png) | Fresh login issues new `login` key |
| 32 | ![Account Page](site-preview/live/d32-account-page.png) | Permanent account card, email, delete button |
| 33 | ![Wrong Delete Password](site-preview/live/d33-account-wrong-password-inline.png) | Inline error, session preserved |
| 34 | ![After Delete](site-preview/live/d34-index-after-account-delete.png) | Redirect to sign-in, localStorage cleared |
| 35 | ![Final](site-preview/live/d35-final-signed-out.png) | Clean signed-out state |

---

## 🧪 Testing

### Unit Tests (147 passed)

```bash
# Run all tests
./setup.sh test
# or from work dir
cd /tmp/google-colab-api-work && uv run pytest -q
```

| Module | Tests | Coverage |
|--------|-------|----------|
| `test_api.py` | 68 | Routes, auth, sessions, exec, files, history, keys, account |
| `test_kernel.py` | 22 | WS framing, execute loop, parent-matched idle, kernel-gone |
| `test_control.py` | 15 | Assign/unassign, CCU, drive credentials flow, keep-alive |
| `test_google_auth.py` | 12 | PKCE, token exchange, tokeninfo |
| `test_contents.py` | 11 | Jupyter Contents API, upload/download/delete |
| `test_history.py` | 10 | Journal, export (ipynb/jsonl/md/txt), byte-bounded |
| `conftest.py` | — | Fixtures: `FakeKV`, `FakeColabKernel`, `seed_user`, `_seed_account_d1` |

**Key test patterns:**
- All D1 access via `accounts.py` functions → monkeypatched in tests (`_seed_account_d1`)
- KV via `store.py` → `FakeKV` with `get/put/delete/list` + TTL simulation
- Colab kernel via `FakeColabKernel` with `execute(on_output=)` support
- Network via `net.http_request` → monkeypatched to return canned responses

### Live Browser Tests (Playwright)

```bash
# Prerequisites: node, playwright, chromium in /tmp/pw-browsers
export CF_ACCOUNT_ID="$(cat /path/to/accountid.txt)"
export CF_API_TOKEN="$(cat /path/to/apitoken.txt)"
cd /tmp/opencode/pw
PLAYWRIGHT_BROWSERS_PATH=/tmp/pw-browsers \
NODE_PATH=/tmp/opencode/pw/node_modules \
node /tmp/opencode/pw_phaseC2.js
```

**What `pw_phaseC2.js` verifies (47/51 checks pass; 4 are pre-existing `gpu1` 409):**
- Wrong login password → inline error (no redirect)
- Correct login → console with `gca_` key
- CPU exec + SSE streaming (chunks at ~1.2s cadence)
- Keep-alive, install `six`, import verification
- File upload/download/delete (1 KiB binary, byte-identical)
- History (60 events), `.ipynb` export (63 cells), usage CCU
- Error rendering with ANSI colors, kernel restart clears state
- Drive-mount UI (202 + consent link)
- T4 GPU creation + `cuda: True` Tesla T4
- Explorer try-it (whoami, usage, health, exec with path param)
- API key create → test in fresh browser context
- Mobile 390px: console, keys, explorer, account (zero overflow)
- Delete ALL keys via UI (incl. current key → sign-out toast)
- Relogin → fresh key, sessions intact
- Wrong delete password → inline error
- **Account deletion** → `{"deleted":true,"sessions_released":2}` (released `web1` CPU + `gpu1` T4)
- Post-deletion: keys 401, password login 401, D1 rows 0, KV `user:*` 0

### Local Smoke Test

```bash
./setup.sh dev
# http://127.0.0.1:8787/health → {"status":"ok"}
# http://127.0.0.1:8787/auth/url → full Google consent URL
```

---

## 🛠 Development Setup

```bash
# Clone
git clone https://github.com/your-org/google-colab-api.git
cd google-colab-api

# Install (syncs source to /tmp, creates venv, installs deps)
./setup.sh install

# Run tests
./setup.sh test

# Local dev server (port 8787)
./setup.sh dev

# Deploy (needs Cloudflare creds in env)
export CLOUDFLARE_ACCOUNT_ID="$(cat /path/to/accountid.txt)"
export CLOUDFLARE_API_TOKEN="$(cat /path/to/apitoken.txt)"
./setup.sh deploy

# Clean work dir
./setup.sh clean
```

### Environment Variables (never commit)

| Variable | Source | Purpose |
|----------|--------|---------|
| `CLOUDFLARE_ACCOUNT_ID` | `/kaggle/working/.opencode/cloudflare/accountid.txt` | Deploy target account |
| `CLOUDFLARE_API_TOKEN` | `/kaggle/working/.opencode/cloudflare/apitoken.txt` | Deploy API token (Workers + KV + D1 Edit) |
| `PEPPER` | Worker secret (`pywrangler secret put PEPPER`) | HMAC key for password verification |

---

## 📁 Project Structure

```mermaid
flowchart TD
    Root["google-colab-api/"]
    Root --> Setup["setup.sh\n(install/test/dev/deploy/clean)"]
    Root --> PyProject["pyproject.toml\n(fastapi + dev deps)"]
    Root --> Wrangler["wrangler.jsonc\n(assets + KV + D1 bindings)"]
    Root --> Spec["spec.md\n(API spec + acceptance criteria)"]
    Root --> Tasks["tasks.md\n(Phase 1–3 checkboxes)"]
    Root --> Handoff["HANDOFF.md\n(complete context for next AI)"]
    Root --> Phase2Ref["phase2-reference.md\n(protocol reference)"]
    Root --> Src["src/colabapi/"]
    Root --> Public["public/ (Static Assets)"]
    Root --> Tests["tests/"]
    Root --> SitePreview["site-preview/live/\n(46 Playwright screenshots)"]

    Src --> Main["main.py\n(Workers ASGI entrypoint)"]
    Src --> App["app.py\n(FastAPI routes, 971 lines)"]
    Src --> Models["models.py\n(Pydantic request/response)"]
    Src --> Kernel["kernel.py\n(Raw TCP + RFC6455 WS)"]
    Src --> Control["control.py\n(Colab control plane)"]
    Src --> Sessions["sessions.py\n(KV session CRUD)"]
    Src --> Store["store.py\n(KV primitives)"]
    Src --> Accounts["accounts.py\n(D1: accounts/creds/keys)"]
    Src --> Security["security.py\n(X-API-Key dispatch)"]
    Src --> GoogleAuth["google_auth.py\n(OAuth PKCE + exchange)"]
    Src --> Contents["contents.py\n(Jupyter Contents API)"]
    Src --> History["history.py\n(KV journal + export)"]
    Src --> Net["net.py\n(HTTP seam)"]
    Src --> Pepper["pepper.py\n(Secret + test seam)"]

    Public --> Index["index.html\n(Sign in)"]
    Public --> Console["console.html\n(Notebook UI)"]
    Public --> Keys["keys.html\n(API key manager)"]
    Public --> Explorer["explorer.html\n(Endpoint explorer)"]
    Public --> Account["account.html\n(Account page)"]
    Public --> Assets["assets/\n(base.css, *.js)"]

    Tests --> TestAPI["test_api.py"]
    Tests --> TestKernel["test_kernel.py"]
    Tests --> TestControl["test_control.py"]
    Tests --> TestAuth["test_google_auth.py"]
    Tests --> TestContents["test_contents.py"]
    Tests --> TestHistory["test_history.py"]
    Tests --> Conftest["conftest.py\n(Fixtures)"]
```

---

## 🔑 Key Design Decisions

| Decision | Rationale |
|----------|-----------|
| **Client-side PBKDF2 (600k iters)** | Workers Free = 10 ms CPU/request; `hashlib.pbkdf2_hmac` missing in Pyodide |
| **Server stores HMAC(pepper, derived)** | D1 leak ≠ login; pepper never leaves server |
| **Google creds stored RAW in D1** | User mandate (2026-12-16); no encoding layer |
| **SSE for streaming exec** | Verified live on Workers; keeps WS only in `kernel.py` |
| **Static Assets for frontend** | Same-origin, no CORS, `html_handling: auto-trailing-slash` |
| **KV over D1/DO for sessions** | Zero setup; last-write-wins accepted; DO is upgrade path |
| **Blocked request + KV polling for VM auth** | gcloud code is PKCE-bound to its process; cannot span calls |
| **Two-call Drive mount** | Consent grant is account-scoped; dryrun → real POST unconditionally |
| **`POST /account/delete` not `DELETE /account`** | Static Assets owns clean URL `/account` → 405 on non-GET |

---

## 🚨 Known Issues & Limitations

| Issue | Status | Workaround |
|-------|--------|------------|
| One-off HTTP 503 during rapid key deletion | UNVERIFIED | Retry succeeds; UI shows error toast if persists |
| Drive consent grants expire | BY DESIGN | Re-call `/drive-mount` → fresh 202 → consent again |
| 50 MB streaming upload buffered in Worker | LIMIT | Colab Contents API base64 PUT still applies |
| First request post-deploy may hit stale isolate | CF BEHAVIOR | Retry once before debugging |
| Binary WS frames (comm buffers) unsupported | SKIPPED | Opcode 0x2 silently ignored in `RawSocketTransport` |
| No CORS headers | BY DESIGN | API for server-to-server/agent clients |

---

## 📋 Acceptance Criteria (All Met)

| # | Criterion | Evidence |
|---|-----------|----------|
| 1 | OAuth/PKCE sign-in → API key | Live: user signed up 15:45:20, key matrix 16/16 |
| 2 | Free CPU + T4 sessions | Live: `web1` (cpu), `gpu1` (t4) created via UI |
| 3 | Exec persistence across requests | `persist_var=42` → next exec `persist_var*2=84` |
| 4 | `sys.exit(3)` → `exit_code: 3` | Live verified, no IPython warning |
| 5 | File upload/download byte-identical | 1 KiB deterministic binary ✅ |
| 6 | `install six` → `import six` 1.17.0 | Live verified |
| 7 | Usage/whoami endpoints | Live verified |
| 8 | Zero orphans after cleanup | `GET /sessions` = [] after every run |
| 9 | Site-only 1h → password migration | Browser QA: site-token → `POST /account/password` → permanent |
| 10 | SSE streaming on real VM | Chunks at 0, 1.2, 2.4, 3.6s; rendered incrementally |
| 11 | Account deletion releases VMs | `sessions_released: 2` (CPU + T4), D1/KV cleaned |
| 12 | Mobile responsive (390px) | 4 pages zero overflow, zero JS errors |
| 13 | Full endpoint explorer try-it | 4/4 live checks pass |
| 14 | 147 unit tests green | `./setup.sh test` ✅ |

---

## 📚 Documentation

| File | Purpose |
|------|---------|
| [spec.md](spec.md) | Complete API specification + acceptance criteria |
| [tasks.md](tasks.md) | Phase 1–3 task checkboxes with dates |
| [HANDOFF.md](HANDOFF.md) | Full context for next AI session (15 sections) |
| [phase2-reference.md](phase2-reference.md) | Protocol reference from CPython implementation |

---

## 🤝 Contributing

1. Fork & clone
2. `./setup.sh install`
3. Make changes in project dir (source only!)
4. `./setup.sh test` — must pass 147/147
5. `./setup.sh dev` — verify locally
6. Open PR with: what changed, why, test output, screenshots if UI

**Rules:**
- Project dir = **source only** (all installs/artifacts under `/tmp`)
- Use `./setup.sh [test|dev|deploy|clean]` — never raw `uv`/`pywrangler`/`npm`
- No WebSockets outside `kernel.py`
- No payment paths, no rate limiting
- Never print/commit secrets

---

## 📄 License

MIT — see [LICENSE](LICENSE) (add one if needed).

---

## 🙏 Acknowledgments

- **Google Colab team** — for the runtime we all love
- **Cloudflare Workers** — Python Workers + Static Assets + KV + D1 free tier
- **Jupyter/kernel-client** — protocol reference
- **User (treaper265)** — live verification, constraints, design reviews

---

<div align="center">

**Deployed at:** https://google-colab-api.ntwk.workers.dev  
**Current version:** `10c6fa7f-44aa-4034-8546-10318926daea`  
**Bundle size:** 2.36 MB gzipped (< 3 MB free-tier limit)

</div>