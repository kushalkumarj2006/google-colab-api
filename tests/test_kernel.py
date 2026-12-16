import asyncio
import json
import uuid

import pytest

from colabapi import kernel as kernel_mod
from conftest import HttpRecorder


class MockTransport(kernel_mod.Transport):
    """Scripted frames. A frame may be a str or a callable(msg_id) -> str.

    When frames run out, recv blocks so the execute loop's idle timeout fires.
    """

    def __init__(self, frames):
        self.frames = list(frames)
        self.sent: list[str] = []
        self._index = 0
        self.closed = False

    async def open(self):
        pass

    async def send(self, text):
        self.sent.append(text)

    async def recv(self):
        if self._index >= len(self.frames):
            await asyncio.sleep(3600)
        frame = self.frames[self._index]
        self._index += 1
        if callable(frame):
            # sent[0] is always the execute_request; sent[-1] would break when
            # an on_message hook interleaves stdin replies mid-execution.
            msg_id = json.loads(self.sent[0])["header"]["msg_id"]
            frame = frame(msg_id)
        return frame

    def close(self):
        self.closed = True


def frame(msg_type, content, channel, parent=None, session="s1"):
    msg_id = uuid.uuid4().hex
    return json.dumps({
        "header": {"msg_id": msg_id, "msg_type": msg_type, "username": "kernel",
                   "session": session, "date": "2026-12-16T00:00:00Z", "version": "5.3"},
        "parent_header": {"msg_id": parent} if parent else {},
        "metadata": {},
        "content": content,
        "channel": channel,
    })


def reply_frame(msg_id, status="ok"):
    return json.dumps({
        "header": {"msg_id": uuid.uuid4().hex, "msg_type": "execute_reply", "username": "kernel",
                   "session": "s1", "date": "2026-12-16T00:00:00Z", "version": "5.3"},
        "parent_header": {"msg_id": msg_id},
        "metadata": {},
        "content": {"status": status},
        "channel": "shell",
    })


def make_kernel(frames, **kwargs):
    transport = MockTransport(frames)
    kern = kernel_mod.ColabKernel("https://proxy.example.test", "tok",
                                  kernel_id=kwargs.pop("kernel_id", "k1"),
                                  session_id=kwargs.pop("session_id", "s1"),
                                  transport=transport)
    return kern, transport


def idle():
    # Live Colab sends parentless busy/idle broadcasts too; only the
    # parent-matched idle completes an execution, so scripted idles carry one.
    return lambda mid: frame("status", {"execution_state": "idle"}, "iopub", parent=mid)


def stray_idle():
    return frame("status", {"execution_state": "idle"}, "iopub")


def stream(text, name="stdout"):
    # Output messages are only collected when the parent matches the execution.
    return lambda mid: frame("stream", {"name": name, "text": text}, "iopub", parent=mid)


async def test_execute_collects_outputs_and_reply():
    kern, transport = make_kernel([stream("hello\n"), idle(), lambda mid: reply_frame(mid)])
    outputs, code = await kern.execute("print('hello')", timeout=5)
    assert code == 0
    assert outputs == [{"type": "stream", "name": "stdout", "text": "hello\n"}]
    sent = json.loads(transport.sent[0])
    assert sent["channel"] == "shell"
    assert sent["header"]["msg_type"] == "execute_request"
    assert sent["content"]["code"] == "print('hello')"
    assert sent["content"]["allow_stdin"] is False
    assert sent["content"]["store_history"] is True
    assert transport.closed is False


async def test_exit_code_systemexit_matrix():
    def err(ename, evalue):
        return {"type": "error", "ename": ename, "evalue": evalue, "traceback": []}

    cases = [
        ([err("SystemExit", "3")], 3),
        ([err("SystemExit", "")], 0),
        ([err("SystemExit", "None")], 0),
        ([err("SystemExit", "0")], 0),
        ([err("SystemExit", "boom")], 1),
        ([err("ValueError", "bad")], 1),
        ([{"type": "stream", "name": "stdout", "text": "x"}, err("SystemExit", "2"), err("ValueError", "y")], 1),
        ([], 0),
    ]
    for outputs, expected in cases:
        assert kernel_mod.exit_code_from_outputs(outputs) == expected, f"case {outputs} -> {expected}"


async def test_kernel_dead_raises_lost():
    dead = frame("status", {"execution_state": "dead"}, "iopub")
    kern, _ = make_kernel([stream("partial"), dead])
    with pytest.raises(kernel_mod.KernelLostError):
        await kern.execute("code", timeout=5)


async def test_idle_timeout_raises_kernel_timeout():
    kern, _ = make_kernel([stream("never finishes")])
    with pytest.raises(kernel_mod.KernelTimeout):
        await kern.execute("code", timeout=0.05)


async def test_unlimited_timeout_waits_for_reply():
    kern, _ = make_kernel([stream("done"), idle(), lambda mid: reply_frame(mid)])
    outputs, code = await kern.execute("code", timeout=0)
    assert code == 0
    assert len(outputs) == 1


async def test_foreign_messages_ignored():
    foreign = frame("stream", {"name": "stdout", "text": "other"}, "iopub", parent="some-other-msg")
    kern, _ = make_kernel([foreign, stream("mine"), idle(), lambda mid: reply_frame(mid)])
    outputs, code = await kern.execute("code", timeout=5)
    assert code == 0
    texts = [o.get("text") for o in outputs]
    assert texts == ["mine"]


async def test_synthesized_error_from_reply():
    kern, _ = make_kernel([idle(), lambda mid: reply_frame(mid, status="error")])
    outputs, code = await kern.execute("code", timeout=5)
    assert code == 1
    assert any(o["type"] == "error" for o in outputs)


async def test_ws_url_and_params():
    kern, _ = make_kernel([], kernel_id="k9")
    url = kern.ws_url()
    assert url.startswith("wss://proxy.example.test/api/kernels/k9/channels?")
    assert "token=tok" in url
    assert "colab-runtime-proxy-token=tok" in url
    assert "session_id=s1" in url


async def test_ensure_kernel_posts_jupyter_api(monkeypatch):
    captured = {}

    def responder(method, url, headers, json_body, params):
        captured.update({"method": method, "url": url, "body": json_body,
                         "headers": headers, "params": params})
        return 200, json.dumps({"id": "new-kernel-id"})

    HttpRecorder(responder, monkeypatch)
    kern = kernel_mod.ColabKernel("https://proxy.example.test", "tok")
    await kern.ensure_kernel()
    assert kern.kernel_id == "new-kernel-id"
    assert captured["method"] == "POST"
    assert captured["url"] == "https://proxy.example.test/api/kernels"
    assert captured["body"] == {"name": "python3", "path": None}
    assert captured["headers"]["X-Colab-Runtime-Proxy-Token"] == "tok"
    assert captured["params"]["token"] == "tok"


async def test_ensure_kernel_skips_when_id_present(monkeypatch):
    def responder(*args):
        raise AssertionError("should not be called")

    HttpRecorder(responder, monkeypatch)
    kern = kernel_mod.ColabKernel("https://u.test", "tok", kernel_id="existing")
    await kern.ensure_kernel()
    assert kern.kernel_id == "existing"


async def test_list_kernels_returns_ids(monkeypatch):
    captured = {}

    def responder(method, url, headers, json_body, params):
        captured.update({"method": method, "url": url, "headers": headers})
        return 200, json.dumps([{"id": "k1"}, {"id": "k2"}, {"nope": 1}])

    HttpRecorder(responder, monkeypatch)
    ids = await kernel_mod.list_kernels("https://proxy.example.test/", "tok")
    assert ids == ["k1", "k2"]
    assert captured["method"] == "GET"
    assert captured["url"] == "https://proxy.example.test/api/kernels"
    assert captured["headers"]["X-Colab-Runtime-Proxy-Token"] == "tok"


async def test_list_kernels_failure_returns_empty(monkeypatch):
    def responder(*args):
        return 500, ""

    HttpRecorder(responder, monkeypatch)
    assert await kernel_mod.list_kernels("https://u.test", "tok") == []


async def test_stray_parentless_idle_does_not_complete():
    kern, _ = make_kernel([stray_idle(),
                           lambda mid: frame("stream", {"name": "stdout", "text": "out"}, "iopub", parent=mid),
                           lambda mid: reply_frame(mid),
                           idle()])
    outputs, code = await kern.execute("code", timeout=5)
    assert code == 0
    assert [o.get("text") for o in outputs] == ["out"]


async def test_outputs_arriving_after_reply_still_collected():
    kern, _ = make_kernel([lambda mid: reply_frame(mid),
                           lambda mid: frame("stream", {"name": "stdout", "text": "late"}, "iopub", parent=mid),
                           idle()])
    outputs, code = await kern.execute("code", timeout=5)
    assert code == 0
    assert [o.get("text") for o in outputs] == ["late"]


def test_frame_roundtrip_all_length_classes():
    for size in (0, 5, 125, 126, 300, 65535, 65536, 70000):
        payload = (bytes(range(256)) * (size // 256 + 1))[:size]
        frames, rest = kernel_mod.parse_frames(kernel_mod.encode_frame(payload))
        assert rest == b""
        assert len(frames) == 1
        fin, opcode, parsed = frames[0]
        assert fin and opcode == 0x1
        assert parsed == payload


def test_parse_frames_multiple_and_partial():
    f1 = kernel_mod.encode_frame(b"first-message")
    f2 = kernel_mod.encode_frame(b"", opcode=0x9)
    blob = f1 + f2
    frames, rest = kernel_mod.parse_frames(blob)
    assert len(frames) == 2 and rest == b""
    partial, remaining = kernel_mod.parse_frames(blob[: len(f1) - 3])
    assert partial == []
    assert remaining == blob[: len(f1) - 3]


def test_normalize_output_shapes():
    assert kernel_mod.normalize_output("stream", {"name": "stderr", "text": "e"}) == \
        {"type": "stream", "name": "stderr", "text": "e"}
    result = kernel_mod.normalize_output("execute_result", {"data": {"text/plain": "42"}, "execution_count": 1})
    assert result["type"] == "result" and result["data"]["text/plain"] == "42"
    display = kernel_mod.normalize_output("display_data", {"data": {"image/png": "BASE64"}})
    assert display["type"] == "display" and display["data"]["image/png"] == "BASE64"
    err = kernel_mod.normalize_output("error", {"ename": "E", "evalue": "v", "traceback": ["tb"]})
    assert err == {"type": "error", "ename": "E", "evalue": "v", "traceback": ["tb"]}


def colab_request_frame():
    # Colab's proprietary drivefs request (phase2-reference.md §2/§3).
    return json.dumps({
        "header": {"msg_id": "cr-1", "msg_type": "colab_request", "username": "kernel",
                   "session": "s1", "date": "2026-12-16T00:00:00Z", "version": "5.3"},
        "parent_header": {},
        "metadata": {"colab_msg_id": "cm-1"},
        "content": {"request": {"authType": "dfs_ephemeral"}},
        "channel": "iopub",
    })


async def test_on_message_hook_sees_every_frame():
    seen = []

    async def hook(msg):
        seen.append(msg["header"].get("msg_type"))

    kern, _ = make_kernel([colab_request_frame(), stream("out"), idle(),
                           lambda mid: reply_frame(mid)])
    outputs, code = await kern.execute("code", timeout=5, on_message=hook)
    assert code == 0
    assert seen.count("colab_request") == 1
    assert "stream" in seen and "status" in seen
    assert [o.get("text") for o in outputs] == ["out"]


async def test_on_message_hook_may_be_sync():
    seen = []
    kern, _ = make_kernel([stream("x"), idle(), lambda mid: reply_frame(mid)])
    await kern.execute("code", timeout=5,
                       on_message=lambda m: seen.append(m["header"].get("msg_type")))
    assert "stream" in seen and "execute_reply" in seen


async def test_on_message_hook_errors_do_not_break_execution():
    async def bad_hook(msg):
        raise RuntimeError("hook boom")

    kern, _ = make_kernel([stream("still-works"), idle(), lambda mid: reply_frame(mid)])
    outputs, code = await kern.execute("code", timeout=5, on_message=bad_hook)
    assert code == 0
    assert [o.get("text") for o in outputs] == ["still-works"]


async def test_allow_stdin_flag_in_envelope():
    kern, transport = make_kernel([lambda mid: reply_frame(mid), idle()])
    await kern.execute("code", timeout=5, allow_stdin=True)
    assert json.loads(transport.sent[0])["content"]["allow_stdin"] is True


async def test_send_colab_reply_frame_shape():
    kern, transport = make_kernel([lambda mid: reply_frame(mid), idle()])
    await kern.send_colab_reply("cm-9", {"msg_id": "cr-1", "session": "s1"})
    sent = json.loads(transport.sent[0])
    assert sent["channel"] == "stdin"
    assert sent["header"]["msg_type"] == "input_reply"
    assert sent["header"]["session"] == "s1"
    assert sent["parent_header"] == {"msg_id": "cr-1", "session": "s1"}
    assert sent["content"] == {"value": {"type": "colab_reply", "colab_msg_id": "cm-9"}}


async def test_input_request_interception_and_reply():
    holder = {}
    seen_request = {}

    async def hook(msg):
        if msg["header"].get("msg_type") == "input_request":
            seen_request["msg"] = msg
            await holder["kern"].send_input_reply("42", msg["header"])

    def input_req(mid):
        return frame("input_request", {"prompt": "Your code: "}, "stdin", parent=mid)

    kern, transport = make_kernel([input_req, lambda mid: reply_frame(mid), idle()])
    holder["kern"] = kern
    outputs, code = await kern.execute("code", timeout=5, allow_stdin=True, on_message=hook)
    assert code == 0
    reply = json.loads(transport.sent[1])
    assert reply["channel"] == "stdin"
    assert reply["header"]["msg_type"] == "input_reply"
    assert reply["content"] == {"value": "42"}
    # The scripted input_request was parented to the execute_request…
    assert seen_request["msg"]["parent_header"]["msg_id"] == \
        json.loads(transport.sent[0])["header"]["msg_id"]
    # …and the reply's parent is the input_request's own header (Jupyter
    # stdin semantics, same as the reference _send_colab_reply).
    assert reply["parent_header"] == seen_request["msg"]["header"]