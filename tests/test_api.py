"""Route-level tests: real FastAPI app, all external seams mocked."""

import base64
import inspect
import json
import time

import pytest
from fastapi.testclient import TestClient

from colabapi import accounts, control, contents as contents_mod, google_auth
from colabapi import kernel as kernel_mod, pepper as pepper_mod, store
from colabapi.app import create_app
from conftest import seed_session, seed_user

API_KEY = "gcs_testkey"
HEADERS = {"X-API-Key": API_KEY}


@pytest.fixture
def client(kv):
    return TestClient(create_app())


def test_health_no_auth(client):
    response = client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_protected_routes_require_key(client, kv):
    response = client.get("/sessions")
    assert response.status_code == 401
    assert "error" in response.json()


def test_invalid_key_rejected(client, kv, monkeypatch):
    _seed_account_d1(monkeypatch, key_row=None)
    response = client.get("/sessions", headers={"X-API-Key": "gca_wrong"})
    assert response.status_code == 401


def test_auth_url_creates_pending_state(client, kv):
    response = client.post("/auth/url")
    assert response.status_code == 200
    body = response.json()
    assert "client_id" in body["auth_url"]
    assert body["state"]
    pending_key = f"pending:{body['state']}"
    assert pending_key in kv.data


def test_auth_token_new_identity_is_site_only_pending(client, kv, monkeypatch):
    state = client.post("/auth/url").json()["state"]

    async def fake_exchange(code, verifier):
        assert code == "the-code"
        assert verifier  # PKCE verifier from the pending-state record
        return {"access_token": "at", "expires_in": 3599, "refresh_token": "rt", "scope": "openid"}

    async def fake_tokeninfo(token):
        return {"email": "human@example.com"}

    async def fake_account_by_email(db, email):
        return None  # new identity

    monkeypatch.setattr(google_auth, "exchange_code", fake_exchange)
    monkeypatch.setattr(google_auth, "tokeninfo", fake_tokeninfo)
    monkeypatch.setattr(accounts, "get_db", lambda: object())
    monkeypatch.setattr(accounts, "load_account_by_email", fake_account_by_email)

    response = client.post("/auth/token", json={"code": "the-code", "state": state})
    assert response.status_code == 200
    body = response.json()
    assert body["account"] == "site-only"
    assert body["requires_password"] is True
    assert body["site_token"].startswith("gcs_")
    assert body["email"] == "human@example.com"
    assert any(k.startswith("sitetoken:") for k in kv.data)
    assert any(k.startswith("user:") and k.endswith(":meta") for k in kv.data)
    assert "api_key" not in body


def test_auth_token_returning_account_gets_key(client, kv, monkeypatch):
    state = client.post("/auth/url").json()["state"]

    async def fake_exchange(code, verifier):
        return {"access_token": "at", "expires_in": 3599, "refresh_token": "rt", "scope": "openid"}

    async def fake_tokeninfo(token):
        return {"email": "human@example.com"}

    saved = {}

    async def fake_account_by_email(db, email):
        return {"user_id": "acc1", "email": email}

    async def fake_save_creds(db, user_id, creds, email=""):
        saved["creds"] = creds

    async def fake_create_key(db, user_id, api_key, label="default", expires_at=None):
        saved["key"] = (user_id, label)
        return 1

    monkeypatch.setattr(google_auth, "exchange_code", fake_exchange)
    monkeypatch.setattr(google_auth, "tokeninfo", fake_tokeninfo)
    monkeypatch.setattr(accounts, "get_db", lambda: object())
    monkeypatch.setattr(accounts, "load_account_by_email", fake_account_by_email)
    monkeypatch.setattr(accounts, "save_creds", fake_save_creds)
    monkeypatch.setattr(accounts, "create_key_row", fake_create_key)

    response = client.post("/auth/token", json={"code": "the-code", "state": state})
    assert response.status_code == 200
    body = response.json()
    assert body["account"] == "password"
    assert body["api_key"].startswith("gca_")
    assert saved["key"] == ("acc1", "google-login")
    assert saved["creds"]["refresh_token"] == "rt"


def test_auth_token_state_single_use(client, kv, monkeypatch):
    state = client.post("/auth/url").json()["state"]

    async def fake_exchange(code, verifier):
        return {"access_token": "at", "expires_in": 3599, "refresh_token": "rt", "scope": ""}

    async def fake_tokeninfo(token):
        return {}

    async def fake_account_by_email(db, email):
        return None

    monkeypatch.setattr(google_auth, "exchange_code", fake_exchange)
    monkeypatch.setattr(google_auth, "tokeninfo", fake_tokeninfo)
    monkeypatch.setattr(accounts, "get_db", lambda: object())
    monkeypatch.setattr(accounts, "load_account_by_email", fake_account_by_email)

    assert client.post("/auth/token", json={"code": "c", "state": state}).status_code == 200
    second = client.post("/auth/token", json={"code": "c", "state": state})
    assert second.status_code == 400


def test_auth_token_bad_state(client):
    response = client.post("/auth/token", json={"code": "c", "state": "nope"})
    assert response.status_code == 400


def test_create_session(client, kv, monkeypatch):
    seed_user(kv)
    assignment = {"endpoint": "m-s-new", "runtimeProxyInfo":
                  {"token": "pt", "url": "https://p.test", "tokenExpiresInSeconds": 3600}}

    async def fake_assign(token, hardware):
        assert hardware == "t4"
        return assignment

    monkeypatch.setattr(control, "assign", fake_assign)
    response = client.post("/sessions", json={"hardware": "t4", "name": "mine"}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "mine"
    assert body["hardware"] == "t4"
    assert "token" not in json.dumps(body)
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert sessions["mine"]["endpoint"] == "m-s-new"


def test_create_session_duplicate_name_409(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)

    async def fake_assign(token, hardware):
        return {"endpoint": "m-s-x", "runtimeProxyInfo": {"token": "t", "url": "u", "tokenExpiresInSeconds": 3600}}

    monkeypatch.setattr(control, "assign", fake_assign)
    response = client.post("/sessions", json={"name": "sess1"}, headers=HEADERS)
    assert response.status_code == 409


def test_create_session_unknown_hardware_422(client, kv):
    seed_user(kv)
    response = client.post("/sessions", json={"hardware": "h100"}, headers=HEADERS)
    assert response.status_code == 422


def test_list_sessions_prunes_dead(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, name="alive", endpoint="m-s-alive")
    seed_session(kv, name="dead", endpoint="m-s-gone")

    async def fake_list(token):
        return [{"endpoint": "m-s-alive"}]

    monkeypatch.setattr(control, "list_assignments", fake_list)
    response = client.get("/sessions", headers=HEADERS)
    assert response.status_code == 200
    names = [s["name"] for s in response.json()]
    assert names == ["alive"]
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert "dead" not in sessions


def test_delete_session_releases_and_removes(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    unassigned = []

    async def fake_unassign(token, endpoint):
        unassigned.append(endpoint)

    monkeypatch.setattr(control, "unassign", fake_unassign)
    response = client.delete("/sessions/sess1", headers=HEADERS)
    assert response.status_code == 200
    assert unassigned == ["m-s-test"]
    assert json.loads(kv.data["user:user1:sessions"]) == {}


def test_delete_session_failure_keeps_record(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)

    async def fake_unassign(token, endpoint):
        raise control.ApiError("backend down")

    monkeypatch.setattr(control, "unassign", fake_unassign)
    response = client.delete("/sessions/sess1", headers=HEADERS)
    assert response.status_code == 502
    assert "sess1" in json.loads(kv.data["user:user1:sessions"])


def test_get_missing_session_404(client, kv):
    seed_user(kv)
    response = client.get("/sessions/nope", headers=HEADERS)
    assert response.status_code == 404


class FakeColabKernel:
    last_code = None
    executed = []
    raise_error = None
    hook_frames = []   # msgs fed to on_message during the main execute
    replies = []       # ("colab"|"input", value_or_msg_id, parent_header)
    outputs = None     # override; default is a single stream output
    last_kwargs = {}

    def __init__(self, url, token, kernel_id=None, session_id=None, transport=None):
        self.kernel_id = kernel_id
        self._jupyter_session = session_id or "newsess"

    async def ensure_kernel(self):
        self.kernel_id = self.kernel_id or "k-new"

    async def connect(self):
        pass

    async def execute(self, code, timeout=30.0, allow_stdin=False, on_message=None,
                      on_output=None):
        FakeColabKernel.executed.append(code)
        FakeColabKernel.last_code = code
        FakeColabKernel.last_kwargs = {"timeout": timeout, "allow_stdin": allow_stdin}
        if FakeColabKernel.raise_error:
            raise FakeColabKernel.raise_error
        if on_message is not None:
            for msg in FakeColabKernel.hook_frames:
                await on_message(msg)
        outputs = FakeColabKernel.outputs
        if outputs is None:
            outputs = [{"type": "stream", "name": "stdout", "text": "hi\n"}]
        outputs = list(outputs)
        if on_output is not None:
            for output in outputs:
                result = on_output(output)
                if inspect.isawaitable(result):
                    await result
        return outputs, 0

    async def send_input_reply(self, value, parent_header):
        FakeColabKernel.replies.append(("input", value, parent_header))

    async def send_colab_reply(self, colab_msg_id, parent_header):
        FakeColabKernel.replies.append(("colab", colab_msg_id, parent_header))

    async def close(self):
        pass


@pytest.fixture
def fake_kernel(monkeypatch):
    FakeColabKernel.last_code = None
    FakeColabKernel.executed = []
    FakeColabKernel.raise_error = None
    FakeColabKernel.hook_frames = []
    FakeColabKernel.replies = []
    FakeColabKernel.outputs = None
    FakeColabKernel.last_kwargs = {}
    monkeypatch.setattr(kernel_mod, "ColabKernel", FakeColabKernel)
    return FakeColabKernel


COLAB_REQUEST = {
    "header": {"msg_id": "cr-1", "msg_type": "colab_request", "session": "s1"},
    "parent_header": {},
    "metadata": {"colab_msg_id": "cm-1"},
    "content": {"request": {"authType": "dfs_ephemeral"}},
    "channel": "iopub",
}
INPUT_REQUEST = {
    "header": {"msg_id": "ir-1", "msg_type": "input_request", "session": "s1"},
    "parent_header": {"msg_id": "exec-1"},
    "metadata": {},
    "content": {"prompt": "Your code: "},
    "channel": "stdin",
}


def test_warmup_runs_before_user_code_and_is_not_returned(client, kv, fake_kernel):
    from colabapi.app import WARMUP_CODE

    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec", json={"code": "print(1)"}, headers=HEADERS)
    assert response.status_code == 200
    assert fake_kernel.executed[0] == WARMUP_CODE
    assert fake_kernel.executed[-1] == "print(1)"
    # warm-up outputs are discarded: only the user code's output is returned
    assert len(response.json()["outputs"]) == 1


def test_exec_runs_and_persists_kernel_id(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec", json={"code": "print(1)"}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["outputs"][0]["text"] == "hi\n"
    assert body["exit_code"] == 0
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert sessions["sess1"]["kernel_id"] == "k-new"


def test_exec_kernel_lost_prunes_session(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.raise_error = kernel_mod.KernelLostError("Kernel is dead")
    response = client.post("/sessions/sess1/exec", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 410
    assert json.loads(kv.data["user:user1:sessions"]) == {}


def test_restart_kernel_clears_ids(client, kv):
    seed_user(kv)
    record = seed_session(kv)
    record["kernel_id"] = "old-k"
    kv.data["user:user1:sessions"] = json.dumps({"sess1": record})
    response = client.post("/sessions/sess1/restart-kernel", headers=HEADERS)
    assert response.status_code == 200
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert sessions["sess1"]["kernel_id"] is None


def test_install_embeds_packages_safely(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/install",
                           json={"packages": ["numpy", "it's-a-trap"]}, headers=HEADERS)
    assert response.status_code == 200
    code = FakeColabKernel.last_code
    assert "'numpy'" in code or '"numpy"' in code
    assert "uv" in code and "pip" in code


def test_drive_mount_needs_consent_202(client, kv, fake_kernel, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [COLAB_REQUEST]

    async def fake_flow(token, endpoint):
        assert endpoint == "m-s-test"
        return "needs_consent", "https://drive.test/consent"

    monkeypatch.setattr(control, "drive_credentials_flow", fake_flow)
    response = client.post("/sessions/sess1/drive-mount", json={}, headers=HEADERS)
    assert response.status_code == 202
    body = response.json()
    assert body["status"] == "needs_drive_auth"
    assert body["auth_url"] == "https://drive.test/consent"
    # the hook replied anyway so drivefs could not hang
    assert fake_kernel.replies == [("colab", "cm-1", COLAB_REQUEST["header"])]
    assert "drive.mount('/content/drive'" in fake_kernel.last_code
    assert "force_remount=False" in fake_kernel.last_code
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert sessions["sess1"]["kernel_id"] == "k-new"


def test_drive_mount_success_200(client, kv, fake_kernel, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [COLAB_REQUEST]
    fake_kernel.outputs = [{"type": "stream", "name": "stdout", "text": "Mounted at /content/drive\n"}]

    async def fake_flow(token, endpoint):
        return "propagated", None

    monkeypatch.setattr(control, "drive_credentials_flow", fake_flow)
    response = client.post("/sessions/sess1/drive-mount",
                           json={"path": "/content/drive"}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "mounted"
    assert body["mount_path"] == "/content/drive"
    assert fake_kernel.replies[0][0] == "colab"


def test_drive_mount_failed_500(client, kv, fake_kernel, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [COLAB_REQUEST]
    fake_kernel.outputs = [{"type": "error", "ename": "DriveError", "evalue": "nope", "traceback": []}]

    async def failing_flow(token, endpoint):
        raise control.ApiError("backend down")

    monkeypatch.setattr(control, "drive_credentials_flow", failing_flow)
    response = client.post("/sessions/sess1/drive-mount", json={}, headers=HEADERS)
    assert response.status_code == 500
    assert response.json()["status"] == "failed"
    # propagation failed, but the reply still went out (no hang)
    assert fake_kernel.replies[0][0] == "colab"


INPUT_REQUEST_URL = {
    "header": {"msg_id": "ir-1", "msg_type": "input_request", "session": "s1"},
    "parent_header": {"msg_id": "exec-1"},
    "metadata": {},
    "content": {"prompt": "Go to: https://accounts.google.com/o/oauth2/auth?xyz=1 "
                          "Enter verification code: "},
    "channel": "stdin",
}


def test_vm_auth_captures_url_and_answers_empty_on_deadline(client, kv, fake_kernel, monkeypatch):
    import colabapi.app as app_mod
    from colabapi import store as store_mod
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [INPUT_REQUEST_URL]
    fake_kernel.outputs = [{"type": "error", "ename": "AuthorizationError",
                            "evalue": "Error fetching credentials", "traceback": []}]
    monkeypatch.setattr(app_mod, "AUTH_POLL_SECONDS", 0.15)
    monkeypatch.setattr(app_mod, "AUTH_POLL_INTERVAL", 0.05)
    saved = []
    real_save = store_mod.save_auth_flow

    async def spy_save(k, uid, nm, rec):
        saved.append(rec)
        return await real_save(k, uid, nm, rec)

    monkeypatch.setattr(store_mod, "save_auth_flow", spy_save)
    response = client.post("/sessions/sess1/auth", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert saved and saved[0]["status"] == "awaiting_code"
    assert saved[0]["url"] == "https://accounts.google.com/o/oauth2/auth?xyz=1"
    # deadline hit -> answered "" so gcloud fails cleanly; record cleaned up
    assert fake_kernel.replies == [("input", "", INPUT_REQUEST_URL["header"])]
    assert store_mod.auth_key("user1", "sess1") not in kv.data


def test_vm_auth_uses_code_from_pending_record(client, kv, fake_kernel):
    from colabapi import store as store_mod
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [INPUT_REQUEST]
    kv.data[store_mod.auth_key("user1", "sess1")] = json.dumps(
        {"url": "https://u", "status": "awaiting_code", "code": "the-code"})
    response = client.post("/sessions/sess1/auth", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "authenticated"
    assert fake_kernel.replies == [("input", "the-code", INPUT_REQUEST["header"])]
    assert store_mod.auth_key("user1", "sess1") not in kv.data


def test_vm_auth_answers_colab_request(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [COLAB_REQUEST]
    response = client.post("/sessions/sess1/auth", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "authenticated"
    assert fake_kernel.replies == [("colab", "cm-1", COLAB_REQUEST["header"])]
    assert "USE_AUTH_EPHEM'] = '0" in fake_kernel.last_code
    assert fake_kernel.last_kwargs["allow_stdin"] is True


def test_vm_auth_status_idle_and_awaiting(client, kv):
    seed_user(kv)
    response = client.get("/sessions/sess1/auth/status", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "idle"
    kv.data["user:user1:auth:sess1"] = json.dumps(
        {"url": "https://accounts.google.com/x", "status": "awaiting_code"})
    response = client.get("/sessions/sess1/auth/status", headers=HEADERS)
    body = response.json()
    assert body["status"] == "awaiting_code"
    assert body["auth_url"] == "https://accounts.google.com/x"


def test_vm_auth_complete_delivers_code(client, kv):
    seed_user(kv)
    kv.data["user:user1:auth:sess1"] = json.dumps({"url": "https://u", "status": "awaiting_code"})
    response = client.post("/sessions/sess1/auth/complete", json={"code": "abc"}, headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["delivered"] is True
    flow = json.loads(kv.data["user:user1:auth:sess1"])
    assert flow["code"] == "abc"


def test_vm_auth_complete_no_flow_404(client, kv):
    seed_user(kv)
    response = client.post("/sessions/sess1/auth/complete", json={"code": "abc"}, headers=HEADERS)
    assert response.status_code == 404


def test_keep_alive_route(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    calls = []

    async def fake_keep_alive(token, endpoint):
        calls.append((token, endpoint))
        return True

    monkeypatch.setattr(control, "keep_alive", fake_keep_alive)
    response = client.post("/sessions/sess1/keep-alive", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "ok"
    assert calls == [("google-access-token", "m-s-test")]


def test_files_routes(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    calls = []

    class FakeContents:
        def __init__(self, url, token):
            calls.append(("init", url, token))

        async def list_dir(self, path):
            calls.append(("list", path))
            return {"content": [{"name": "x", "type": "file"}]}

        async def upload(self, content_b64, remote_path):
            calls.append(("upload", remote_path, content_b64))

        async def download(self, remote_path):
            calls.append(("download", remote_path))
            return b"file-bytes"

        async def rm(self, remote_path):
            calls.append(("rm", remote_path))

    monkeypatch.setattr(contents_mod, "ContentsClient", FakeContents)

    response = client.get("/sessions/sess1/files?path=content", headers=HEADERS)
    assert response.status_code == 200 and response.json()["content"][0]["name"] == "x"
    assert ("list", "content") in calls

    payload = base64.b64encode(b"data").decode()
    response = client.put("/sessions/sess1/files", json={"path": "content/f.txt", "content_b64": payload},
                          headers=HEADERS)
    assert response.status_code == 200
    assert ("upload", "content/f.txt", payload) in calls

    response = client.get("/sessions/sess1/files/content?path=content/f.txt", headers=HEADERS)
    assert response.status_code == 200 and response.content == b"file-bytes"

    response = client.delete("/sessions/sess1/files?path=content/f.txt", headers=HEADERS)
    assert response.status_code == 200
    assert ("rm", "content/f.txt") in calls


def test_files_not_found_propagates_404(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)

    class MissingContents:
        def __init__(self, url, token):
            pass

        async def list_dir(self, path):
            raise contents_mod.ContentsNotFoundError(path)

    monkeypatch.setattr(contents_mod, "ContentsClient", MissingContents)
    response = client.get("/sessions/sess1/files", headers=HEADERS)
    assert response.status_code == 404


def test_usage(client, kv, monkeypatch):
    seed_user(kv)

    async def fake_ccu(token):
        return {"current_balance": 3.0, "consumption_rate_hourly": 0.5, "assignments_count": 1}

    monkeypatch.setattr(control, "ccu_info", fake_ccu)
    response = client.get("/usage", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["current_balance"] == 3.0


def test_whoami(client, kv, monkeypatch):
    seed_user(kv)

    async def fake_tokeninfo(token):
        return {"email": "test@example.com", "scope": "openid", "expires_in": 3000}

    monkeypatch.setattr(google_auth, "tokeninfo", fake_tokeninfo)
    response = client.get("/auth/whoami", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["email"] == "test@example.com"
    assert response.json()["account"] == "site-only"


def test_logout_releases_sessions_and_clears_keys(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, name="s1", endpoint="m-s-1")
    released = []

    async def fake_unassign(token, endpoint):
        if endpoint == "m-s-bad":
            raise control.ApiError("nope")
        released.append(endpoint)

    seed_session(kv, name="s2", endpoint="m-s-bad")
    monkeypatch.setattr(control, "unassign", fake_unassign)

    response = client.delete("/auth", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["sessions_released"] == 1
    assert body["account"] == "deleted"
    assert released == ["m-s-1"]
    assert not any(k.startswith("sitetoken:") for k in kv.data)
    assert not any(k.startswith("user:") for k in kv.data)


def test_token_refresh_on_expiry(client, kv, monkeypatch):
    seed_user(kv, expires_in=10)
    refreshed = {"access_token": "new-at", "expires_in": 3599, "refresh_token": "rt", "scope": "openid"}

    async def fake_refresh(rt):
        assert rt == "google-refresh-token"
        return refreshed

    async def fake_ccu(token):
        assert token == "new-at"
        return {"current_balance": 0, "consumption_rate_hourly": 0, "assignments_count": 0}

    monkeypatch.setattr(google_auth, "refresh", fake_refresh)
    monkeypatch.setattr(control, "ccu_info", fake_ccu)
    response = client.get("/usage", headers=HEADERS)
    assert response.status_code == 200
    creds = json.loads(kv.data["user:user1:google"])
    assert creds["access_token"] == "new-at"


def test_history_records_execution(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec", json={"code": "print(1)"}, headers=HEADERS)
    assert response.status_code == 200
    response = client.get("/sessions/sess1/history", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["count"] >= 1
    exec_events = [e for e in body["events"] if e["event_type"] == "execution"]
    assert exec_events and exec_events[-1]["code"] == "print(1)"


def test_history_export_ipynb(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    client.post("/sessions/sess1/exec", json={"code": "print(1)"}, headers=HEADERS)
    response = client.get("/sessions/sess1/history/export?format=ipynb", headers=HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/json")
    assert "sess1.ipynb" in response.headers["content-disposition"]
    nb = response.json()
    assert nb["nbformat"] == 4
    assert any(c["cell_type"] == "code" for c in nb["cells"])


def test_history_export_bad_format_422(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.get("/sessions/sess1/history/export?format=pdf", headers=HEADERS)
    assert response.status_code == 422


def test_history_survives_session_delete(client, kv, fake_kernel, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    client.post("/sessions/sess1/exec", json={"code": "x"}, headers=HEADERS)

    async def fake_unassign(token, endpoint):
        pass

    monkeypatch.setattr(control, "unassign", fake_unassign)
    assert client.delete("/sessions/sess1", headers=HEADERS).status_code == 200
    response = client.get("/sessions/sess1/history", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["count"] >= 1


# --- Gap tests from the NotebookLM suite audit (2026-12-16) ---

def test_create_session_invalid_name_422(client, kv):
    seed_user(kv)
    response = client.post("/sessions", json={"name": "bad name!"}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()


def test_exec_negative_timeout_422(client, kv):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec", json={"code": "x", "timeout": -5}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()


def test_install_empty_packages_422(client, kv):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/install", json={"packages": []}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()


def test_auth_token_missing_fields_422(client, kv):
    response = client.post("/auth/token", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()


def test_upload_empty_path_422(client, kv):
    seed_user(kv)
    # the route's emptiness check strips slashes only: "" and "/" are 422,
    # checked BEFORE session resolution
    response = client.put("/sessions/sess1/files",
                          json={"path": "", "content_b64": "eA=="}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()
    response = client.put("/sessions/sess1/files",
                          json={"path": "/", "content_b64": "eA=="}, headers=HEADERS)
    assert response.status_code == 422


def test_exec_missing_session_404(client, kv):
    seed_user(kv)
    response = client.post("/sessions/nope/exec", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 404


def test_exec_kernel_timeout_504_keeps_record(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.raise_error = kernel_mod.KernelTimeout("No kernel message for 30s")
    response = client.post("/sessions/sess1/exec", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 504
    assert "sess1" in json.loads(kv.data["user:user1:sessions"])


def test_exec_kernel_error_502_keeps_record(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.raise_error = kernel_mod.KernelError("boom")
    response = client.post("/sessions/sess1/exec", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 502
    assert "sess1" in json.loads(kv.data["user:user1:sessions"])


def test_create_session_quota_429(client, kv, monkeypatch):
    seed_user(kv)

    async def quota_assign(token, hardware):
        raise control.QuotaError()

    monkeypatch.setattr(control, "assign", quota_assign)
    response = client.post("/sessions", json={"hardware": "t4"}, headers=HEADERS)
    assert response.status_code == 429
    assert "error" in response.json()


def test_session_vanished_server_side_410_pruned(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, expires_in=10)  # within the refresh margin -> reconciliation

    async def empty_list(token):
        return []

    monkeypatch.setattr(control, "list_assignments", empty_list)
    response = client.get("/sessions/sess1", headers=HEADERS)
    assert response.status_code == 410
    assert json.loads(kv.data["user:user1:sessions"]) == {}


def test_drive_mount_custom_path_and_force(client, kv, fake_kernel, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [COLAB_REQUEST]

    async def fake_flow(token, endpoint):
        return "propagated", None

    monkeypatch.setattr(control, "drive_credentials_flow", fake_flow)
    response = client.post("/sessions/sess1/drive-mount",
                           json={"path": "/content/mydrive", "force_remount": True},
                           headers=HEADERS)
    assert response.status_code == 200
    assert "drive.mount('/content/mydrive'" in fake_kernel.last_code
    assert "force_remount=True" in fake_kernel.last_code


def test_vm_auth_cancel_when_flow_record_vanishes(client, kv, fake_kernel, monkeypatch):
    import colabapi.app as app_mod
    from colabapi import store as store_mod
    seed_user(kv)
    seed_session(kv)
    fake_kernel.hook_frames = [INPUT_REQUEST_URL]
    fake_kernel.outputs = [{"type": "error", "ename": "AuthorizationError",
                            "evalue": "Error fetching credentials", "traceback": []}]
    monkeypatch.setattr(app_mod, "AUTH_POLL_SECONDS", 0.15)
    monkeypatch.setattr(app_mod, "AUTH_POLL_INTERVAL", 0.05)

    async def gone(kv_arg, uid, nm):
        return None  # record vanished (TTL/cancel) -> hook must answer "" and move on

    monkeypatch.setattr(store_mod, "load_auth_flow", gone)
    response = client.post("/sessions/sess1/auth", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["status"] == "failed"
    assert fake_kernel.replies == [("input", "", INPUT_REQUEST_URL["header"])]


def test_keep_alive_failed_status(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)

    async def failing_keep_alive(token, endpoint):
        return False

    monkeypatch.setattr(control, "keep_alive", failing_keep_alive)
    response = client.post("/sessions/sess1/keep-alive", headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["note"]


def test_history_export_md_and_txt_routes(client, kv):
    seed_user(kv)
    response = client.get("/sessions/sess1/history/export?format=md", headers=HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/markdown")
    assert "# Colab session: sess1" in response.text
    response = client.get("/sessions/sess1/history/export?format=txt", headers=HEADERS)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    assert "Colab session log: sess1" in response.text

# --- Phase 2+ : env injection, execute-notebook, recover, automation/run,
# --- streaming upload, logout purge

def test_exec_env_injection_prepends_prelude(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec",
                           json={"code": "print(1)", "env": {"FOO": "bar", "A B": "x'y"}},
                           headers=HEADERS)
    assert response.status_code == 200
    executed = fake_kernel.executed[-1]
    assert executed.startswith("import os\n")
    assert "os.environ['FOO'] = 'bar'" in executed
    assert executed.endswith("print(1)")
    # the journal keeps the user's code and env KEYS only (values may be secrets)
    history = json.loads(kv.data["user:user1:history:sess1"])
    assert history[-1]["code"] == "print(1)"
    assert history[-1]["env_keys"] == ["A B", "FOO"]


def test_exec_without_env_is_unchanged(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec", json={"code": "print(1)"}, headers=HEADERS)
    assert response.status_code == 200
    assert fake_kernel.executed[-1] == "print(1)"


def test_exec_env_non_string_values_422(client, kv):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/exec",
                           json={"code": "x", "env": {"K": 5}}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()


NOTEBOOK = {
    "cells": [
        {"cell_type": "markdown", "source": "# title"},
        {"cell_type": "code", "source": ["print('a')\n", "print('b')\n"]},
        {"cell_type": "code", "source": "print('c')"},
    ],
    "nbformat": 4, "nbformat_minor": 5, "metadata": {},
}


def test_execute_notebook_runs_code_cells_in_order(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/execute-notebook",
                           json={"notebook": NOTEBOOK}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["cells_total"] == 3 and body["cells_executed"] == 2
    assert body["stopped_on_error"] is False
    cells = body["notebook"]["cells"]
    assert cells[0] == NOTEBOOK["cells"][0]
    assert fake_kernel.executed[1] == "print('a')\nprint('b')\n"
    assert fake_kernel.executed[2] == "print('c')"
    assert cells[1]["execution_count"] == 1
    assert cells[1]["outputs"][0]["output_type"] == "stream"
    assert cells[2]["execution_count"] == 2


def test_execute_notebook_stop_on_error(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.outputs = [{"type": "error", "ename": "ValueError",
                            "evalue": "boom", "traceback": []}]
    response = client.post("/sessions/sess1/execute-notebook",
                           json={"notebook": NOTEBOOK}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["cells_executed"] == 1 and body["stopped_on_error"] is True
    assert "outputs" not in body["notebook"]["cells"][2]


def test_execute_notebook_invalid_422(client, kv):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/execute-notebook",
                           json={"notebook": {"nope": True}}, headers=HEADERS)
    assert response.status_code == 422
    assert "error" in response.json()


def test_execute_notebook_kernel_lost_prunes(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.raise_error = kernel_mod.KernelLostError("Kernel is dead")
    response = client.post("/sessions/sess1/execute-notebook",
                           json={"notebook": NOTEBOOK}, headers=HEADERS)
    assert response.status_code == 410
    assert json.loads(kv.data["user:user1:sessions"]) == {}


def test_recover_refreshes_prunes_and_lists_untracked(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, name="s1", endpoint="m-s-1", kernel_id="k-old")

    async def fake_list(token):
        return [
            {"endpoint": "m-s-1", "accelerator": "NONE", "variant": 0,
             "runtimeProxyInfo": {"token": "new-pt", "url": "https://p.test",
                                  "tokenExpiresInSeconds": 3600}},
            {"endpoint": "m-s-untracked", "accelerator": "T4", "variant": 1,
             "runtimeProxyInfo": {"token": "pt2", "url": "https://p2.test",
                                  "tokenExpiresInSeconds": 3600}},
        ]

    async def fake_list_kernels(url, token):
        return ["k-old", "k-other"]

    monkeypatch.setattr(control, "list_assignments", fake_list)
    monkeypatch.setattr(kernel_mod, "list_kernels", fake_list_kernels)

    response = client.post("/sessions/recover", json={}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["recovered"] == [{"name": "s1", "endpoint": "m-s-1", "kernel_active": True}]
    assert body["pruned"] == []
    assert body["adopted"] == []
    assert body["untracked"] == ["m-s-untracked"]
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert sessions["s1"]["token"] == "new-pt"
    assert sessions["s1"]["kernel_id"] == "k-old"


def test_recover_prunes_dead_and_adopts(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, name="s1", endpoint="m-s-gone")

    async def fake_list(token):
        return [{"endpoint": "m-s-live", "accelerator": "T4", "variant": 1,
                 "runtimeProxyInfo": {"token": "pt", "url": "https://p.test",
                                      "tokenExpiresInSeconds": 3600}}]

    async def fake_list_kernels(url, token):
        return []

    monkeypatch.setattr(control, "list_assignments", fake_list)
    monkeypatch.setattr(kernel_mod, "list_kernels", fake_list_kernels)

    response = client.post("/sessions/recover", json={"adopt": True}, headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["pruned"] == ["s1"]
    assert len(body["adopted"]) == 1
    adopted = body["adopted"][0]
    assert adopted["hardware"] == "t4" and adopted["kernel_active"] is False
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert len(sessions) == 1
    assert sessions[adopted["name"]]["endpoint"] == "m-s-live"


def test_recover_kernel_mismatch_resets_session(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, name="s1", endpoint="m-s-1", kernel_id="k-dead",
                 session_id="old-session")

    async def fake_list(token):
        return [{"endpoint": "m-s-1", "accelerator": "NONE", "variant": 0,
                 "runtimeProxyInfo": {"token": "pt", "url": "https://p.test",
                                      "tokenExpiresInSeconds": 3600}}]

    async def fake_list_kernels(url, token):
        return ["k-live"]

    monkeypatch.setattr(control, "list_assignments", fake_list)
    monkeypatch.setattr(kernel_mod, "list_kernels", fake_list_kernels)
    response = client.post("/sessions/recover", json={}, headers=HEADERS)
    assert response.status_code == 200
    sessions = json.loads(kv.data["user:user1:sessions"])
    assert sessions["s1"]["kernel_id"] == "k-live"
    assert sessions["s1"]["session_id"] is None


async def _ephemeral_assign(token, hardware):
    return {"endpoint": "m-s-eph", "runtimeProxyInfo":
            {"token": "pt", "url": "https://p.test", "tokenExpiresInSeconds": 3600}}


def test_automation_run_provisions_execs_and_releases(client, kv, monkeypatch, fake_kernel):
    seed_user(kv)
    released = []

    async def fake_unassign(token, endpoint):
        released.append(endpoint)

    monkeypatch.setattr(control, "assign", _ephemeral_assign)
    monkeypatch.setattr(control, "unassign", fake_unassign)
    response = client.post("/automation/run", json={"code": "print(1)", "hardware": "t4"},
                           headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["outputs"][0]["text"] == "hi\n"
    assert body["exit_code"] == 0 and body["hardware"] == "t4"
    assert released == ["m-s-eph"]
    assert "user:user1:sessions" not in kv.data


def test_automation_run_releases_vm_on_kernel_error(client, kv, monkeypatch, fake_kernel):
    seed_user(kv)
    released = []

    async def fake_unassign(token, endpoint):
        released.append(endpoint)

    monkeypatch.setattr(control, "assign", _ephemeral_assign)
    monkeypatch.setattr(control, "unassign", fake_unassign)
    fake_kernel.raise_error = kernel_mod.KernelError("boom")
    response = client.post("/automation/run", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 502
    assert released == ["m-s-eph"]


def test_automation_run_quota_propagates_429(client, kv, monkeypatch):
    seed_user(kv)

    async def fake_assign(token, hardware):
        raise control.QuotaError()

    monkeypatch.setattr(control, "assign", fake_assign)
    response = client.post("/automation/run", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 429


def test_automation_run_unassign_failure_warns(client, kv, monkeypatch, fake_kernel):
    seed_user(kv)

    async def failing_unassign(token, endpoint):
        raise control.ApiError("nope")

    monkeypatch.setattr(control, "assign", _ephemeral_assign)
    monkeypatch.setattr(control, "unassign", failing_unassign)
    response = client.post("/automation/run", json={"code": "x"}, headers=HEADERS)
    assert response.status_code == 200
    assert "release failed" in response.json()["warning"]


def test_files_upload_stream_endpoint(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    calls = []

    class FakeContents:
        def __init__(self, url, token):
            pass

        async def upload(self, content_b64, remote_path):
            calls.append((remote_path, content_b64))

    monkeypatch.setattr(contents_mod, "ContentsClient", FakeContents)
    payload = b"\x00\x01binary-data"
    response = client.post("/sessions/sess1/files/upload?path=content/big.bin",
                           content=payload, headers=HEADERS)
    assert response.status_code == 200
    assert response.json() == {"uploaded": "content/big.bin", "bytes": len(payload)}
    assert calls == [("content/big.bin", base64.b64encode(payload).decode("ascii"))]


def test_files_upload_stream_empty_path_422(client, kv):
    seed_user(kv)
    seed_session(kv)
    response = client.post("/sessions/sess1/files/upload?path=",
                           content=b"x", headers=HEADERS)
    assert response.status_code == 422


def test_logout_purges_user_keys(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv, name="s1", endpoint="m-s-1")
    kv.data["user:user1:history:s1"] = json.dumps([{"event_type": "execution"}])
    kv.data["user:user1:auth:s1"] = json.dumps({"status": "awaiting_code"})

    async def fake_unassign(token, endpoint):
        pass

    monkeypatch.setattr(control, "unassign", fake_unassign)
    response = client.delete("/auth", headers=HEADERS)
    assert response.status_code == 200
    assert response.json()["purged_keys"] >= 2
    assert not any(k.startswith("user:user1:") for k in kv.data)
    assert not any(k.startswith("sitetoken:") for k in kv.data)


# --- Phase 3: accounts, keys, login, migration, SSE exec-stream --------------

def _seed_account_d1(monkeypatch, *, key_row=None, account=None, creds=None):
    """Wire the D1 seams for a permanent-account (gca_) request path."""
    state = {"touched": []}
    monkeypatch.setattr(accounts, "get_db", lambda: object())

    async def fake_load_key_row(db, api_key):
        return key_row

    async def fake_load_account(db, user_id):
        return account

    async def fake_load_creds(db, user_id):
        return creds

    async def fake_touch(db, key_id):
        state["touched"].append(key_id)

    monkeypatch.setattr(accounts, "load_key_row", fake_load_key_row)
    monkeypatch.setattr(accounts, "load_account", fake_load_account)
    monkeypatch.setattr(accounts, "load_creds", fake_load_creds)
    monkeypatch.setattr(accounts, "touch_key_last_used", fake_touch)
    return state


ACCOUNT_CREDS = {"access_token": "at", "expires_at": time.time() + 3600,
                 "refresh_token": "rt", "scope": "openid"}


def test_gca_key_resolves_via_d1(client, kv, monkeypatch):
    _seed_account_d1(
        monkeypatch,
        key_row={"id": 7, "user_id": "acc1", "expires_at": None},
        account={"user_id": "acc1", "email": "a@b.c"},
        creds=ACCOUNT_CREDS)

    async def fake_tokeninfo(token):
        return {"email": "a@b.c"}

    monkeypatch.setattr(google_auth, "tokeninfo", fake_tokeninfo)
    response = client.get("/auth/whoami", headers={"X-API-Key": "gca_somekey"})
    assert response.status_code == 200
    assert response.json()["account"] == "password"


def test_gca_key_expired_401(client, kv, monkeypatch):
    _seed_account_d1(
        monkeypatch,
        key_row={"id": 7, "user_id": "acc1", "expires_at": time.time() - 10},
        account={"user_id": "acc1", "email": "a@b.c"},
        creds=ACCOUNT_CREDS)
    response = client.get("/auth/whoami", headers={"X-API-Key": "gca_somekey"})
    assert response.status_code == 401
    assert "expired" in response.json()["error"]


def test_gca_unknown_key_401(client, kv, monkeypatch):
    _seed_account_d1(monkeypatch, key_row=None)
    response = client.get("/auth/whoami", headers={"X-API-Key": "gca_ghost"})
    assert response.status_code == 401


def test_bad_key_prefix_401(client, kv):
    response = client.get("/auth/whoami", headers={"X-API-Key": "xyz_random"})
    assert response.status_code == 401


def test_site_token_expired_401(client, kv):
    seed_user(kv, account_expires_in=-10)
    response = client.get("/auth/whoami", headers=HEADERS)
    assert response.status_code == 401
    assert "expired" in response.json()["error"]


def test_login_prep_is_enumeration_safe(client, kv, monkeypatch):
    monkeypatch.setattr(accounts, "get_db", lambda: object())

    async def fake_by_email(db, email):
        if email == "known@x.com":
            return {"user_id": "u", "email": email, "pw_salt": "real-salt",
                    "kdf_iters": 600000}
        return None

    monkeypatch.setattr(accounts, "load_account_by_email", fake_by_email)
    known = client.post("/auth/login/prep", json={"email": "known@x.com"})
    unknown = client.post("/auth/login/prep", json={"email": "ghost@x.com"})
    assert known.status_code == unknown.status_code == 200
    assert known.json() == {"salt": "real-salt", "iterations": 600000,
                            "algorithm": "PBKDF2-HMAC-SHA256"}
    assert unknown.json()["iterations"] == 600000 and unknown.json()["salt"]


def _login_seams(monkeypatch, email="a@b.c", derived="derived-xyz"):
    monkeypatch.setattr(pepper_mod, "get_pepper", lambda: b"test-pepper")
    monkeypatch.setattr(accounts, "get_db", lambda: object())
    stored_hash = accounts.pw_hmac(derived)
    account = {"user_id": "acc1", "email": email, "pw_salt": "salt123",
               "pw_hash": stored_hash, "kdf_iters": 600000}

    async def fake_by_email(db, e):
        return account if e == email else None

    async def fake_update_last_login(db, user_id):
        pass

    async def fake_load_creds(db, user_id):
        return dict(ACCOUNT_CREDS, expires_at=time.time() + 3600)

    async def fake_create_key(db, user_id, api_key, label="default", expires_at=None):
        return 1

    monkeypatch.setattr(accounts, "load_account_by_email", fake_by_email)
    monkeypatch.setattr(accounts, "update_last_login", fake_update_last_login)
    monkeypatch.setattr(accounts, "load_creds", fake_load_creds)
    monkeypatch.setattr(accounts, "create_key_row", fake_create_key)
    return account


def test_login_issues_key(client, kv, monkeypatch):
    _login_seams(monkeypatch)
    response = client.post("/auth/login",
                           json={"email": "a@b.c", "derived": "derived-xyz"})
    assert response.status_code == 200
    assert response.json()["api_key"].startswith("gca_")
    assert response.json()["account"] == "password"


def test_login_wrong_password_and_unknown_email_same_401(client, kv, monkeypatch):
    _login_seams(monkeypatch)
    wrong = client.post("/auth/login", json={"email": "a@b.c", "derived": "nope"})
    unknown = client.post("/auth/login", json={"email": "ghost@x.com", "derived": "x"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json() == {"error": "Invalid email or password."}


def test_password_setup_migrates_site_only_to_account(client, kv, monkeypatch):
    seed_user(kv)
    seed_session(kv)
    monkeypatch.setattr(pepper_mod, "get_pepper", lambda: b"test-pepper")
    captured = {}
    monkeypatch.setattr(accounts, "get_db", lambda: object())

    async def fake_create_account(db, user_id, email, salt, pw_hash, iters):
        captured["account"] = (user_id, email, salt, pw_hash, iters)

    async def fake_save_creds(db, user_id, creds, email=""):
        captured["creds"] = creds

    async def fake_create_key(db, user_id, api_key, label="default", expires_at=None):
        captured["key_label"] = label
        return 1

    monkeypatch.setattr(accounts, "create_account", fake_create_account)
    monkeypatch.setattr(accounts, "save_creds", fake_save_creds)
    monkeypatch.setattr(accounts, "create_key_row", fake_create_key)

    response = client.post("/account/password",
                           json={"salt": "my-salt", "derived": "my-derived"},
                           headers=HEADERS)
    assert response.status_code == 200
    body = response.json()
    assert body["account"] == "password" and body["api_key"].startswith("gca_")
    assert captured["account"][:3] == ("user1", "test@example.com", "my-salt")
    assert captured["creds"]["refresh_token"] == "google-refresh-token"
    assert captured["key_label"] == "primary"
    # site-only KV state is gone; sessions survive WITHOUT a ttl (persistent now)
    assert "user:user1:google" not in kv.data
    assert "user:user1:meta" not in kv.data
    assert not any(k.startswith("sitetoken:") for k in kv.data)
    assert "user:user1:sessions" in kv.data
    assert "user:user1:sessions" not in kv._deadlines


def test_password_setup_on_account_409(client, kv, monkeypatch):
    _seed_account_d1(
        monkeypatch,
        key_row={"id": 1, "user_id": "acc1", "expires_at": None},
        account={"user_id": "acc1", "email": "a@b.c"},
        creds=ACCOUNT_CREDS)
    response = client.post("/account/password",
                           json={"salt": "s", "derived": "d"},
                           headers={"X-API-Key": "gca_somekey"})
    assert response.status_code == 409


def test_account_keys_require_password(client, kv):
    seed_user(kv)
    response = client.get("/account/keys", headers=HEADERS)
    assert response.status_code == 403


def test_key_crud(client, kv, monkeypatch):
    _seed_account_d1(
        monkeypatch,
        key_row={"id": 1, "user_id": "acc1", "expires_at": None},
        account={"user_id": "acc1", "email": "a@b.c"},
        creds=ACCOUNT_CREDS)
    captured = {}

    async def fake_list_keys(db, user_id):
        return [{"id": 1, "key_prefix": "gca_ab12…", "user_id": "acc1",
                 "label": "primary", "expires_at": None,
                 "created_at": 1.0, "last_used_at": None}]

    async def fake_create_key(db, user_id, api_key, label="default", expires_at=None):
        captured["create"] = (label, expires_at)
        return 42

    async def fake_load_key_by_id(db, key_id, user_id):
        return {"id": key_id} if key_id == 1 else None

    async def fake_delete_key(db, key_id):
        captured["deleted"] = key_id

    monkeypatch.setattr(accounts, "list_keys", fake_list_keys)
    monkeypatch.setattr(accounts, "create_key_row", fake_create_key)
    monkeypatch.setattr(accounts, "load_key_by_id", fake_load_key_by_id)
    monkeypatch.setattr(accounts, "delete_key_row", fake_delete_key)
    headers = {"X-API-Key": "gca_somekey"}

    response = client.get("/account/keys", headers=headers)
    assert response.status_code == 200 and response.json()[0]["label"] == "primary"

    future = time.time() + 3600
    response = client.post("/account/keys", json={"label": "ci", "expires_at": future},
                           headers=headers)
    assert response.status_code == 200
    assert response.json()["api_key"].startswith("gca_")
    assert captured["create"] == ("ci", future)

    response = client.post("/account/keys", json={"expires_at": time.time() - 5},
                           headers=headers)
    assert response.status_code == 422

    response = client.delete("/account/keys/1", headers=headers)
    assert response.status_code == 200 and captured["deleted"] == 1
    response = client.delete("/account/keys/99", headers=headers)
    assert response.status_code == 404


def test_delete_account_requires_password(client, kv, monkeypatch):
    _seed_account_d1(
        monkeypatch,
        key_row={"id": 1, "user_id": "acc1", "expires_at": None},
        account={"user_id": "acc1", "email": "a@b.c"},
        creds=ACCOUNT_CREDS)
    monkeypatch.setattr(pepper_mod, "get_pepper", lambda: b"test-pepper")
    captured = {}

    async def fake_load_account(db, user_id):
        return {"user_id": "acc1", "email": "a@b.c",
                "pw_hash": accounts.pw_hmac("right-derived")}

    async def fake_delete_user_data(db, user_id):
        captured["d1"] = user_id

    async def fake_unassign(token, endpoint):
        captured.setdefault("unassigned", []).append(endpoint)

    monkeypatch.setattr(accounts, "load_account", fake_load_account)
    monkeypatch.setattr(accounts, "delete_user_data", fake_delete_user_data)
    monkeypatch.setattr(control, "unassign", fake_unassign)
    headers = {"X-API-Key": "gca_somekey"}
    seed_session(kv, user_id="acc1", endpoint="m-s-1")

    wrong = client.post("/account/delete", json={"derived": "wrong"}, headers=headers)
    assert wrong.status_code == 401
    ok = client.post("/account/delete", json={"derived": "right-derived"},
                     headers=headers)
    assert ok.status_code == 200 and ok.json()["deleted"] is True
    assert captured["d1"] == "acc1"
    assert captured["unassigned"] == ["m-s-1"]


def test_logout_password_account_keeps_account(client, kv, monkeypatch):
    _seed_account_d1(
        monkeypatch,
        key_row={"id": 5, "user_id": "acc1", "expires_at": None},
        account={"user_id": "acc1", "email": "a@b.c"},
        creds=ACCOUNT_CREDS)
    captured = {}

    async def fake_delete_key(db, key_id):
        captured["deleted_key"] = key_id

    async def fake_unassign(token, endpoint):
        pass

    monkeypatch.setattr(accounts, "delete_key_row", fake_delete_key)
    monkeypatch.setattr(control, "unassign", fake_unassign)
    seed_session(kv, user_id="acc1", endpoint="m-s-1")
    response = client.delete("/auth", headers={"X-API-Key": "gca_somekey"})
    assert response.status_code == 200
    body = response.json()
    assert body["account"] == "kept" and body["sessions_released"] == 1
    assert captured["deleted_key"] == 5
    # the account path must NOT purge KV (account + creds survive in D1)
    assert "user:acc1:sessions" in kv.data


def _sse_events(response):
    events = []
    for line in response.iter_lines():
        if line.startswith("data: "):
            events.append(json.loads(line[6:]))
    return events


def test_exec_stream_events(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    with client.stream("POST", "/sessions/sess1/exec-stream",
                       json={"code": "print(1)"}, headers=HEADERS) as response:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        events = _sse_events(response)
    assert events[0]["type"] == "started"
    assert {"type": "output",
            "output": {"type": "stream", "name": "stdout", "text": "hi\n"}} in events
    assert events[-1]["type"] == "done" and events[-1]["exit_code"] == 0


def test_exec_stream_error_event(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    fake_kernel.raise_error = kernel_mod.KernelError("boom")
    with client.stream("POST", "/sessions/sess1/exec-stream",
                       json={"code": "x"}, headers=HEADERS) as response:
        events = _sse_events(response)
    assert not any(e["type"] == "done" for e in events)
    errors = [e for e in events if e["type"] == "error"]
    assert errors and errors[0]["status"] == 502


def test_exec_stream_missing_session_404_event(client, kv, fake_kernel):
    seed_user(kv)
    with client.stream("POST", "/sessions/nosuch/exec-stream",
                       json={"code": "x"}, headers=HEADERS) as response:
        events = _sse_events(response)
    errors = [e for e in events if e["type"] == "error"]
    assert errors and errors[0]["status"] == 404


def test_site_only_history_entries_carry_ttl(client, kv, fake_kernel):
    seed_user(kv)
    seed_session(kv)
    client.post("/sessions/sess1/exec", json={"code": "print(1)"}, headers=HEADERS)
    hist_key = "user:user1:history:sess1"
    assert hist_key in kv.data
    assert hist_key in kv._deadlines  # dies with the 1-hour account


async def test_save_google_creds_preserves_refresh_token(kv):
    kv.data["user:u1:google"] = json.dumps({
        "access_token": "old", "expires_at": 1, "refresh_token": "keep-me", "scope": ""})
    await store.save_google_creds(kv, "u1",
                                  {"access_token": "new", "expires_in": 3600})
    creds = json.loads(kv.data["user:u1:google"])
    assert creds["access_token"] == "new"
    assert creds["refresh_token"] == "keep-me"


class FakeDb:
    """Minimal D1 double: records the bound args of the final statement."""

    def __init__(self, existing=None):
        self.existing = existing
        self.bound = ()

    def prepare(self, sql):
        return self

    def bind(self, *args):
        self.bound = args
        return self

    async def run(self):
        return {"success": True, "meta": {"last_row_id": 1}}

    async def all(self):
        return {"success": True, "results": [self.existing] if self.existing else []}


async def test_save_creds_d1_preserves_refresh_token():
    db = FakeDb(existing={"refresh_token": "keep-me"})
    await accounts.save_creds(db, "u1", {"access_token": "new", "expires_at": 1}, "e@x")
    assert db.bound[1] == "new"       # access_token
    assert db.bound[2] == "keep-me"   # refresh_token preserved from existing row
