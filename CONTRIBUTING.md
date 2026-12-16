# Contributing to Google Colab API

Thank you for your interest in contributing! This document outlines the development workflow, coding standards, and hard constraints for this project.

## 🚀 Quick Start

```bash
# Clone the repo
git clone https://github.com/your-org/google-colab-api.git
cd google-colab-api

# Install (syncs source to /tmp, creates venv, installs deps)
./setup.sh install

# Run tests
./setup.sh test

# Local dev server (port 8787)
./setup.sh dev

# Deploy (requires Cloudflare credentials)
export CLOUDFLARE_ACCOUNT_ID="..."
export CLOUDFLARE_API_TOKEN="..."
./setup.sh deploy
```

## 🏗 Project Structure

```
google-colab-api/
├── .github/                 # GitHub workflows, templates
├── public/                  # Static Assets (served as-is)
│   ├── *.html              # Pages: index, console, keys, explorer, account
│   └── assets/             # base.css, *.js (vanilla, no build)
├── src/colabapi/           # Python Workers source
│   ├── app.py              # FastAPI routes (971 lines)
│   ├── kernel.py           # Raw TCP + RFC6455 WebSocket (CRITICAL)
│   ├── control.py          # Colab control plane
│   ├── sessions.py         # KV session management
│   ├── store.py            # KV primitives
│   ├── accounts.py         # D1: accounts, creds, keys
│   ├── security.py         # X-API-Key dispatch + auto-refresh
│   ├── google_auth.py      # OAuth PKCE + exchange
│   ├── contents.py         # Jupyter Contents API
│   ├── history.py          # KV journal + export
│   ├── models.py           # Pydantic models
│   ├── net.py              # HTTP seam
│   └── pepper.py           # Secret + test seam
├── tests/                  # 147 unit tests
│   ├── test_api.py
│   ├── test_kernel.py
│   ├── test_control.py
│   ├── test_google_auth.py
│   ├── test_contents.py
│   ├── test_history.py
│   └── conftest.py         # Fixtures: FakeKV, FakeColabKernel, seeders
├── tests/e2e/              # Playwright browser tests
├── site-preview/live/      # 46 Playwright screenshots (live verification)
├── setup.sh                # THE ONLY way to install/test/dev/deploy
├── pyproject.toml          # deps + pytest config
├── wrangler.jsonc          # Worker config (assets + KV + D1 bindings)
├── spec.md                 # API specification + acceptance criteria
├── tasks.md                # Phase 1-3 task checkboxes
├── HANDOFF.md              # Complete context for next AI session
└── phase2-reference.md     # Protocol reference from CPython impl
```

## 🔒 Hard Constraints (Non-Negotiable)

| Constraint | Enforcement |
|------------|-------------|
| **Free-tier only** | No paid hardware (H100, A100, L4, G4, TPU), no payment paths |
| **WebSockets ONLY in `kernel.py`** | Colab kernels use Jupyter WS protocol; all else is HTTP/SSE |
| **No rate limiting** | Not implemented, not planned |
| **KV + D1 only** | No R2, no Durable Objects (DO is upgrade path, not current) |
| **Google creds RAW in D1** | User mandate: no encoding/encryption layer on tokens |
| **Client-side PBKDF2 (600k)** | Workers Free = 10ms CPU; server stores only HMAC(pepper, derived) |
| **Project dir = source only** | All installs/artifacts under `/tmp` via `setup.sh` |
| **Never commit secrets** | `.opencode/cloudflare/*.txt`, PEPPER, API keys — never printed |

## 🧪 Testing Requirements

### Unit Tests (147 tests)
```bash
./setup.sh test
# Must pass 147/147 before any PR
```

### Test Patterns
- **D1 access** → `accounts.py` functions, monkeypatched via `_seed_account_d1`
- **KV access** → `store.py` functions, `FakeKV` in `conftest.py`
- **Colab kernel** → `FakeColabKernel` with `execute(on_output=)` support
- **Network** → `net.http_request` monkeypatched to return canned responses

### E2E Browser Tests (Playwright)
```bash
# Requires: deployed worker + Cloudflare creds + second Google identity
export CF_ACCOUNT_ID="..."
export CF_API_TOKEN="..."
cd tests/e2e
# Run phases in order:
node pw_phaseA.js    # OAuth sign-in
node pw_phaseB.js    # Site-only 1h verification
node pw_phaseC1.js   # Pre-fix evidence
node pw_phaseC2.js   # Post-fix complete (account deletion)
```

## 📝 Code Style

- **Python**: Type hints on all public functions, `async`/`await` throughout
- **JavaScript**: Vanilla ES6+, no build step, `const`/`let`, strict mode
- **CSS**: Custom properties, mobile-first, `max-width: 860px` breakpoint
- **Commits**: Conventional commits (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`)

## 🔄 Development Workflow

1. **Fork & clone** the repository
2. **Create a feature branch** from `main`
3. **Make changes** in the project directory (source only!)
4. **Run tests**: `./setup.sh test` — must pass 147/147
5. **Local verify**: `./setup.sh dev` — test at `http://127.0.0.1:8787`
6. **Update docs**: `README.md`, `spec.md`, `tasks.md`, `HANDOFF.md`
7. **Open PR** with:
   - Clear title and description
   - What changed, why, test output
   - Screenshots for UI changes
   - Related issue number

## 🚢 Deployment

### Prerequisites
- Cloudflare account with Workers, KV, D1 permissions
- API token with: Account (Workers Scripts:Edit, KV:Edit, D1:Edit)
- `PEPPER` secret uploaded via `pywrangler secret put PEPPER`

### Deploy Process
```bash
export CLOUDFLARE_ACCOUNT_ID="$(cat /path/to/accountid.txt)"
export CLOUDFLARE_API_TOKEN="$(cat /path/to/apitoken.txt)"
./setup.sh deploy
```

**Post-deploy**: First request may hit stale isolate — retry once before debugging.

## 📚 Documentation

| File | Purpose |
|------|---------|
| [README.md](README.md) | Project overview, architecture, API reference, screenshots |
| [spec.md](spec.md) | Complete API specification + acceptance criteria |
| [tasks.md](tasks.md) | Phase 1-3 task checkboxes with dates |
| [HANDOFF.md](HANDOFF.md) | Full context for next AI session (15 sections) |
| [phase2-reference.md](phase2-reference.md) | Protocol reference from CPython implementation |

## 🐛 Reporting Issues

Use the [Bug Report template](.github/ISSUE_TEMPLATE/bug_report.yml) with:
- Clear reproduction steps
- Component affected
- Logs/error messages
- Environment details

## 💡 Feature Requests

Use the [Feature Request template](.github/ISSUE_TEMPLATE/feature_request.yml) and confirm:
- Free-tier only
- WebSockets only in `kernel.py`
- No rate limiting
- KV + D1 only
- Google creds RAW in D1
- Client-side PBKDF2 maintained

## 📄 License

By contributing, you agree that your contributions will be licensed under the [MIT License](LICENSE).

---

**Questions?** Check [HANDOFF.md](HANDOFF.md) for complete context, or open a discussion.