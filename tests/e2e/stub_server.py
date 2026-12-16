"""Stub API server for frontend screenshots: serves public/ + canned JSON
matching the real API shapes (no real account needed)."""

import json
import re
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PUBLIC = Path(__file__).parent.parent.parent / "public"
NOW = time.time()

SESSIONS = [
    {"name": "analysis", "hardware": "cpu", "endpoint": "m-s-demo1",
     "created_at": NOW - 3600, "kernel_active": True},
    {"name": "gpu-job", "hardware": "t4", "endpoint": "m-s-demo2",
     "created_at": NOW - 600, "kernel_active": False},
]

KEYS = [
    {"id": 2, "key_prefix": "gca_tEbKcR", "label": "google-login", "expires_at": None,
     "created_at": NOW - 7200, "last_used_at": NOW - 300},
    {"id": 3, "key_prefix": "gca_tnQYeF", "label": "laptop", "expires_at": NOW + 86400 * 30,
     "created_at": NOW - 86400, "last_used_at": None},
]

FILES = {"content": [
    {"name": "results.csv", "type": "file", "size": 20481},
    {"name": "plots", "type": "directory"},
    {"name": "notes.txt", "type": "file", "size": 512},
]}

HISTORY = [
    {"timestamp": "2026-12-16T15:40:01+00:00", "event_type": "session_created", "hardware": "cpu"},
    {"timestamp": "2026-12-16T15:41:12+00:00", "event_type": "execution",
     "code": "print('hello from your Colab VM')",
     "outputs": [{"type": "stream", "name": "stdout", "text": "hello from your Colab VM\n"}],
     "exit_code": 0},
    {"timestamp": "2026-12-16T15:44:37+00:00", "event_type": "file_operation",
     "op": "upload", "path": "content/results.csv"},
]


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(PUBLIC), **kwargs)

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _sse(self, events, delay=0.15):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        for ev in events:
            self.wfile.write(f"data: {json.dumps(ev)}\n\n".encode())
            self.wfile.flush()
            time.sleep(delay)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            return self._json({"status": "ok"})
        if path == "/auth/whoami":
            return self._json({"email": "demo@example.com",
                               "scope": "openid email colaboratory",
                               "expires_in": 3599, "account": "password",
                               "account_expires_at": None})
        if path == "/sessions":
            return self._json(SESSIONS)
        if re.fullmatch(r"/sessions/[\w-]+", path):
            name = path.rsplit("/", 1)[1]
            s = next((x for x in SESSIONS if x["name"] == name), SESSIONS[0])
            return self._json(s)
        if re.fullmatch(r"/sessions/[\w-]+/files", path):
            time.sleep(0.4)
            return self._json({"content": FILES["content"]})
        if re.fullmatch(r"/sessions/[\w-]+/history", path):
            return self._json({"session": "analysis", "count": len(HISTORY), "events": HISTORY})
        if path == "/account/keys":
            return self._json(KEYS)
        if path == "/usage":
            return self._json({"current_balance": 27.4, "consumption_rate_hourly": 0.06,
                               "assignments_count": 2})
        return super().do_GET()

    def do_POST(self):
        path = self.path.split("?")[0]
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            body = json.loads(raw) if raw else {}
        except Exception:
            body = {}
        if path == "/auth/url":
            return self._json({"auth_url": "https://accounts.google.com/o/oauth2/auth?client_id=...&state=...",
                               "state": "demo-state",
                               "instructions": "Open auth_url, sign in, paste the code."})
        if re.fullmatch(r"/sessions/[\w-]+/exec-stream", path):
            code = (body.get("code") or "").strip()
            if code.startswith("print"):
                events = [
                    {"type": "started", "session": "analysis"},
                    {"type": "output", "output": {"type": "stream", "name": "stdout",
                                                  "text": "hello from your Colab VM\n"}},
                    {"type": "done", "session": "analysis", "exit_code": 0},
                ]
            elif "raise" in code:
                events = [
                    {"type": "started", "session": "analysis"},
                    {"type": "output", "output": {"type": "stream", "name": "stdout",
                        "text": "\x1b[0;31m----------------\x1b[0m\n\x1b[0;31mValueError\x1b[0m: intentional-ui-test\n"}},
                    {"type": "output", "output": {"type": "error", "ename": "ValueError",
                                                  "evalue": "intentional-ui-test",
                                                  "traceback": ["\x1b[0;31mValueError\x1b[0m: intentional-ui-test"]}},
                    {"type": "done", "session": "analysis", "exit_code": 1},
                ]
            else:
                events = [
                    {"type": "started", "session": "analysis"},
                    {"type": "output", "output": {"type": "stream", "name": "stdout", "text": ""}},
                    {"type": "done", "session": "analysis", "exit_code": 0},
                ]
            return self._sse(events)
        if re.fullmatch(r"/sessions/[\w-]+/exec", path):
            return self._json({"session": "analysis",
                               "outputs": [{"type": "stream", "name": "stdout", "text": "ok\n"}],
                               "exit_code": 0})
        if re.fullmatch(r"/sessions/[\w-]+/install", path):
            return self._json({"session": "analysis", "outputs": [], "exit_code": 0})
        if re.fullmatch(r"/sessions/[\w-]+/restart-kernel", path):
            return self._json({"restarted": path.split("/")[2]})
        if re.fullmatch(r"/sessions/[\w-]+/keep-alive", path):
            return self._json({"status": "ok", "endpoint": "m-s-demo1", "note": None})
        if re.fullmatch(r"/sessions", path):
            return self._json({"name": body.get("name") or "new-session",
                               "hardware": body.get("hardware", "cpu"),
                               "endpoint": "m-s-demo3", "created_at": NOW, "kernel_active": False})
        if path == "/sessions/recover":
            return self._json({"recovered": [{"name": "analysis", "endpoint": "m-s-demo1",
                                              "kernel_active": True}],
                               "pruned": [], "adopted": [], "untracked": []})
        if path == "/automation/run":
            return self._json({"outputs": [{"type": "stream", "name": "stdout", "text": "hi\n"}],
                               "exit_code": 0, "hardware": "cpu", "endpoint": "m-s-demo4"})
        if path == "/account/keys":
            return self._json({"api_key": "gca_demoNewKey0000000000000000",
                               "label": body.get("label", "default"),
                               "expires_at": body.get("expires_at"),
                               "note": "Shown exactly once."})
        if path == "/auth/login/prep":
            return self._json({"salt": "demo-salt-demo-salt1", "iterations": 600000,
                               "algorithm": "PBKDF2-HMAC-SHA256"})
        if path == "/auth/login":
            return self._json({"account": "password", "api_key": "gca_demoLoginKey0000000000",
                               "email": "demo@example.com"})
        if path == "/account/password":
            return self._json({"account": "password", "api_key": "gca_demoPrimary000000000",
                               "email": "demo@example.com"})
        if path == "/auth/token":
            return self._json({"account": "site-only", "site_token": "gcs_demoSiteToken000000",
                               "email": "demo@example.com", "requires_password": True,
                               "expires_at": NOW + 3600})
        return self._json({"error": f"stub: POST {path} not implemented"}, 404)

    def do_PUT(self):
        path = self.path.split("?")[0]
        if re.fullmatch(r"/sessions/[\w-]+/files", path):
            return self._json({"uploaded": "content/f.txt"})
        return self._json({"error": f"stub: PUT {path}"}, 404)

    def do_DELETE(self):
        path = self.path.split("?")[0]
        if path == "/auth":
            return self._json({"logged_out": True, "sessions_released": 1, "account": "kept"})
        if re.fullmatch(r"/account/keys/\d+", path):
            return self._json({"deleted": int(path.rsplit("/", 1)[1])})
        if path == "/account":
            return self._json({"deleted": True, "sessions_released": 0})
        if re.fullmatch(r"/sessions/[\w-]+", path):
            return self._json({"stopped": path.rsplit("/", 1)[1]})
        if re.fullmatch(r"/sessions/[\w-]+/files", path):
            return self._json({"deleted": "content/f"})
        return self._json({"error": f"stub: DELETE {path}"}, 404)


if __name__ == "__main__":
    server = ThreadingHTTPServer(("127.0.0.1", 8899), Handler)
    print("stub server on http://127.0.0.1:8899")
    server.serve_forever()