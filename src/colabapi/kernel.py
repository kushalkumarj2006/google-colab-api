"""Jupyter kernel messaging over the Colab runtime-proxy WebSocket.

This is the ONLY module that uses a WebSocket: Colab exposes kernels exclusively
via the Jupyter WS protocol (no HTTP exec path exists). The transport is a seam
(``Transport``) so unit tests run on CPython with a mock.

Why raw TCP instead of ``js.WebSocket`` (verified live 2026-12-16):
- Colab's runtime proxy only bridges WS connections presenting the
  ``X-Colab-Runtime-Proxy-Token`` HEADER; ``js.WebSocket`` cannot set headers
  (headerless upgrade: 404; headerless-but-opened socket: silently dead).
- ``fetch()`` with Upgrade headers gets a real 101 but the response
  ``webSocket`` never bridges upstream messages.
- ``cloudflare:sockets`` TCP + a hand-rolled RFC 6455 client works end-to-end
  (101 + valid accept + kernel reply in ~1s), at the cost of the framing code
  below.

Wire protocol (Colab's DEFAULT subprotocol, verified against
jupyter-kernel-client 0.8/0.9): plain JSON TEXT frames, each
``{header, parent_header, metadata, content, channel}``. Kernel creation is the
standard Jupyter HTTP API: ``POST {url}/api/kernels {"name": "python3"}``.

Two Colab-specific protocol facts proven by live probing:
- The envelope's ``header.session`` MUST equal the connection URL's
  ``session_id`` or the kernel never routes replies back.
- The kernel also broadcasts parentless ``status`` messages (busy/idle); only
  parent-matched ``idle`` completes an execution (CLI semantics).

Phase-2 interception (phase2-reference.md §2): ``execute(on_message=...)``
exposes every parsed frame before filtering, and ``send_input_reply`` /
``send_colab_reply`` write stdin-channel replies — the machinery for the
two-call drive-mount and vm-auth flows.
"""

import asyncio
import base64
import hashlib
import inspect
import json
import os
import struct
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode, urlsplit

from . import net

KERNEL_NAME = "python3"
KERNEL_GONE_STATES = {"dead", "restarting"}
CONNECT_TIMEOUT_SECONDS = 20.0
USERNAME = "colab-api"
CLIENT_AGENT = "colab-api"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
_MAX_FRAME_LOGS = 20


def _log(msg: str):
    """console.log via the JS FFI; no-op on CPython (tests)."""
    try:
        from js import console

        console.log(msg)
    except Exception:
        pass


class KernelError(Exception):
    pass


class KernelLostError(KernelError):
    """Kernel died or is restarting; the session record should be pruned."""


class KernelTimeout(KernelError):
    """No kernel message within the idle timeout."""


class Transport:
    """Minimal async WebSocket seam: open/send/recv/close (text frames)."""

    async def open(self):
        raise NotImplementedError

    async def send(self, text: str):
        raise NotImplementedError

    async def recv(self) -> str:
        raise NotImplementedError

    def close(self):
        raise NotImplementedError


def encode_frame(payload: bytes, opcode: int = 0x1) -> bytes:
    """RFC 6455 client frame (FIN + opcode, masked; clients MUST mask)."""
    head = 0x80 | opcode
    n = len(payload)
    mask = os.urandom(4)
    if n < 126:
        header = struct.pack("!BB", head, 0x80 | n)
    elif n < 65536:
        header = struct.pack("!BBH", head, 0x80 | 126, n)
    else:
        header = struct.pack("!BBQ", head, 0x80 | 127, n)
    masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
    return header + mask + masked


def parse_frames(buf: bytes):
    """Extract complete frames from buf; return (frames, remaining_bytes)."""
    frames = []
    while len(buf) >= 2:
        b0, b1 = buf[0], buf[1]
        fin = bool(b0 & 0x80)
        opcode = b0 & 0x0F
        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        off = 2
        try:
            if length == 126:
                if len(buf) < off + 2:
                    break
                length = struct.unpack("!H", buf[off:off + 2])[0]
                off += 2
            elif length == 127:
                if len(buf) < off + 8:
                    break
                length = struct.unpack("!Q", buf[off:off + 8])[0]
                off += 8
            if masked:
                if len(buf) < off + 4:
                    break
                mask = buf[off:off + 4]
                off += 4
            if len(buf) < off + length:
                break
            payload = buf[off:off + length]
            if masked:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            buf = bytes(buf[off + length:])
            frames.append((fin, opcode, payload))
        except Exception:
            break
    return frames, buf


class RawSocketTransport(Transport):
    """RFC 6455 WebSocket client over Workers TCP sockets (cloudflare:sockets).

    Single-reader discipline: exactly one ``reader.read()`` may be pending at a
    time (the stream rejects concurrent reads); after an idle-timeout the caller
    must close the transport and never read from it again.
    """

    def __init__(self, host: str, port: int, path: str, token: str, agent: str = CLIENT_AGENT):
        self._host = host
        self._port = port
        self._path = path
        self._token = token
        self._agent = agent
        self._sock = None
        self._reader = None
        self._writer = None
        self._buf = b""
        self._frag = b""
        self._pending: list[str] = []

    async def open(self):
        from workers import import_from_javascript
        from js import Object

        sockets = import_from_javascript("cloudflare:sockets")
        opts = Object.new()
        opts.secureTransport = "on"
        sock = sockets.connect(f"{self._host}:{self._port}", opts)
        await sock.opened
        self._sock = sock
        self._reader = sock.readable.getReader()
        self._writer = sock.writable.getWriter()
        await self._handshake()

    async def _handshake(self):
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            f"GET {self._path} HTTP/1.1\r\n"
            f"Host: {self._host}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n"
            f"X-Colab-Runtime-Proxy-Token: {self._token}\r\n"
            f"X-Colab-Client-Agent: {self._agent}\r\n"
            f"\r\n"
        ).encode("ascii")
        await self._write(request)

        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = await self._read_chunk(CONNECT_TIMEOUT_SECONDS)
            if not chunk:
                raise KernelError("Connection closed during WebSocket handshake.")
            buf += chunk
        head, _, rest = buf.partition(b"\r\n\r\n")
        status_line = head.split(b"\r\n")[0].decode("utf-8", "replace")
        _log(f"ws handshake: {status_line}")
        if " 101" not in status_line:
            raise KernelError(f"WebSocket handshake rejected: {status_line}")
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if expected.encode("ascii") not in head:
            raise KernelError("WebSocket handshake accept mismatch.")
        self._buf = rest

    async def _write(self, data: bytes):
        from js import Uint8Array

        await self._writer.write(Uint8Array.new(list(data)))

    async def _read_chunk(self, timeout_s: float | None) -> bytes:
        res = await asyncio.wait_for(self._reader.read(), timeout=timeout_s)
        if res.done:
            return b""
        return bytes(res.value)

    async def send(self, text: str):
        await self._write(encode_frame(text.encode("utf-8")))

    async def recv(self) -> str:
        while True:
            if self._pending:
                return self._pending.pop(0)
            frames, self._buf = parse_frames(self._buf)
            for _fin, opcode, payload in frames:
                if opcode == 0x9:
                    await self._write(encode_frame(payload, opcode=0xA))
                    continue
                if opcode == 0x8:
                    raise KernelError("Kernel closed the WebSocket.")
                if opcode == 0x2:
                    continue
                self._frag += payload
                if _fin:
                    self._pending.append(self._frag.decode("utf-8", "replace"))
                    self._frag = b""
            if self._pending:
                return self._pending.pop(0)
            chunk = await self._read_chunk(None)
            if not chunk:
                raise KernelError("Kernel connection closed.")
            self._buf += chunk

    def close(self):
        try:
            if self._sock is not None:
                self._sock.close()
        except Exception:
            pass


class ColabKernel:
    """One kernel connection to a Colab runtime. Kernel state persists on the VM
    across connections as long as the kernel_id is reused."""

    def __init__(self, url: str, token: str, kernel_id: str | None = None,
                 session_id: str | None = None, transport: Transport | None = None):
        self.url = url.rstrip("/")
        self.token = token
        self.kernel_id = kernel_id
        self.session_id = session_id
        self._transport = transport
        self._jupyter_session = session_id or uuid.uuid4().hex

    def _http_headers(self) -> dict:
        return {
            "X-Colab-Runtime-Proxy-Token": self.token,
            "X-Colab-Client-Agent": "colab-api",
        }

    async def ensure_kernel(self):
        """Create the kernel via the Jupyter HTTP API if we don't have one."""
        if self.kernel_id:
            return
        status, text = await net.http_request(
            "POST",
            f"{self.url}/api/kernels",
            headers=self._http_headers(),
            json_body={"name": KERNEL_NAME, "path": None},
            params={"token": self.token},
        )
        if status < 200 or status >= 300:
            _log(f"kernel create failed: HTTP {status}")
            raise KernelError(f"Kernel creation failed with HTTP {status}.")
        data = net.parse_json(text) or {}
        kernel_id = data.get("id")
        if not kernel_id:
            raise KernelError("Kernel creation response missing kernel id.")
        self.kernel_id = kernel_id
        _log(f"kernel created: {kernel_id}")

    def ws_url(self) -> str:
        base = self.url.replace("https://", "wss://").replace("http://", "ws://")
        params = {
            "session_id": self._jupyter_session,
            "token": self.token,
            "colab-runtime-proxy-token": self.token,
        }
        return f"{base}/api/kernels/{self.kernel_id}/channels?{urlencode(params)}"

    async def connect(self):
        if self._transport is None:
            parts = urlsplit(self.ws_url())
            path = parts.path + (("?" + parts.query) if parts.query else "")
            self._transport = RawSocketTransport(parts.hostname, parts.port or 443, path, self.token)
            await self._transport.open()

    async def execute(self, code: str, timeout: float | None = 30.0,
                      allow_stdin: bool = False, on_message=None, on_output=None) -> tuple[list[dict], int]:
        """Execute code; return (outputs, exit_code).

        ``timeout`` is an IDLE limit: max seconds between kernel messages
        (None or <= 0 = unlimited), mirroring the Colab CLI semantics.

        ``allow_stdin`` lets the kernel emit ``input_request`` prompts (needed
        by the vm-auth flow; phase2-reference.md §4).

        ``on_message(msg)`` — optional hook (sync or async) invoked with EVERY
        parsed frame dict before any filtering: this is where ``colab_request``
        and ``input_request`` interception happens (phase2-reference.md §2).
        Hook exceptions are logged and ignored; the hook cannot change
        completion semantics. Answer prompts from inside the hook with
        ``send_input_reply`` / ``send_colab_reply``.

        ``on_output(output)`` — optional hook (sync or async) invoked with each
        NORMALIZED output dict as it arrives (post parent-filtering), before
        completion: the feed for SSE streaming exec (phase 3). Exceptions are
        logged and ignored like ``on_message``.
        """
        if self._transport is None:
            await self.connect()

        msg_id = uuid.uuid4().hex
        envelope = {
            "header": {
                "msg_id": msg_id,
                "msg_type": "execute_request",
                "username": USERNAME,
                "session": self._jupyter_session,
                "date": datetime.now(timezone.utc).isoformat(),
                "version": "5.3",
            },
            "parent_header": {},
            "metadata": {},
            "content": {
                "code": code,
                "silent": False,
                "store_history": True,
                "user_expressions": {},
                "allow_stdin": allow_stdin,
                "stop_on_error": True,
            },
            "channel": "shell",
        }
        await self._transport.send(json.dumps(envelope))
        _log(f"execute_request sent: msg_id={msg_id[:8]}")

        outputs: list[dict] = []
        reply = None
        saw_idle = False
        frame_seen = 0
        limit = timeout if (timeout is not None and timeout > 0) else None
        # Absolute idle deadline: foreign messages arrive but do NOT reset it,
        # mirroring the Colab CLI's _execute_streaming semantics.
        deadline = (time.monotonic() + limit) if limit else None

        while not (reply is not None and saw_idle):
            wait = None
            if deadline is not None:
                wait = deadline - time.monotonic()
                if wait <= 0:
                    raise KernelTimeout(
                        f"No kernel message for {limit}s ({frame_seen} frames seen); "
                        "execution may be hung. Raise the timeout or restart the kernel."
                    )
            try:
                frame = await asyncio.wait_for(self._transport.recv(), timeout=wait)
            except asyncio.TimeoutError:
                raise KernelTimeout(
                    f"No kernel message for {limit}s ({frame_seen} frames seen); "
                    "execution may be hung. Raise the timeout or restart the kernel."
                ) from None

            try:
                msg = json.loads(frame)
            except (json.JSONDecodeError, TypeError):
                _log("exec frame: unparseable")
                continue
            channel = msg.get("channel")
            header = msg.get("header") or {}
            content = msg.get("content") or {}
            parent = (msg.get("parent_header") or {}).get("msg_id")
            frame_seen += 1
            if frame_seen <= _MAX_FRAME_LOGS:
                _log(f"exec frame: ch={channel} type={header.get('msg_type')} "
                     f"state={content.get('execution_state')} parent_match={parent == msg_id}")

            if on_message is not None:
                try:
                    result = on_message(msg)
                    if inspect.isawaitable(result):
                        await result
                except Exception as exc:
                    _log(f"on_message hook error: {exc}")

            if channel == "iopub" and header.get("msg_type") == "status":
                # Kernel-gone is broadcast to every client without a parent,
                # so it is checked before parent filtering. Colab also broadcasts
                # parentless busy/idle; only the parent-matched idle completes
                # this execution (CLI semantics — stray broadcasts must not).
                state = content.get("execution_state")
                if state in KERNEL_GONE_STATES:
                    raise KernelLostError(f"Kernel is {state}; the session is no longer usable.")
                if state == "idle" and parent == msg_id:
                    saw_idle = True
                continue

            if parent != msg_id:
                continue

            if channel == "iopub":
                msg_type = header.get("msg_type")
                if msg_type in ("stream", "execute_result", "display_data", "error"):
                    output = normalize_output(msg_type, content)
                    outputs.append(output)
                    if on_output is not None:
                        try:
                            result = on_output(output)
                            if inspect.isawaitable(result):
                                await result
                        except Exception as exc:
                            _log(f"on_output hook error: {exc}")
            elif channel == "shell" and header.get("msg_type") == "execute_reply":
                reply = msg

        if reply is not None and reply.get("content", {}).get("status") == "error":
            if not any(o["type"] == "error" for o in outputs):
                outputs.append({
                    "type": "error",
                    "ename": reply["content"].get("ename", "KernelError"),
                    "evalue": reply["content"].get("evalue", "execution failed"),
                    "traceback": reply["content"].get("traceback", []),
                })
        code = exit_code_from_outputs(outputs)
        _log(f"exec done: frames={frame_seen} outputs={len(outputs)} exit={code}")
        return outputs, code

    async def send_input_reply(self, value, parent_header: dict):
        """Answer a kernel prompt (``input_request``) on the stdin channel."""
        if self._transport is None:
            raise KernelError("No kernel connection: replies require an active execute().")
        envelope = {
            "header": {
                "msg_id": uuid.uuid4().hex,
                "msg_type": "input_reply",
                "username": USERNAME,
                "session": self._jupyter_session,
                "date": datetime.now(timezone.utc).isoformat(),
                "version": "5.3",
            },
            "parent_header": parent_header or {},
            "metadata": {},
            "content": {"value": value},
            "channel": "stdin",
        }
        await self._transport.send(json.dumps(envelope))

    async def send_colab_reply(self, colab_msg_id: str, parent_header: dict):
        """Answer a Colab proprietary ``colab_request`` (drivefs propagation).

        Colab expects an ``input_reply`` whose value carries
        ``{"type": "colab_reply", "colab_msg_id": ...}`` — see
        phase2-reference.md §2.
        """
        await self.send_input_reply(
            {"type": "colab_reply", "colab_msg_id": colab_msg_id}, parent_header
        )

    async def close(self):
        if self._transport is not None:
            self._transport.close()
            self._transport = None


async def list_kernels(url: str, token: str) -> list[str]:
    """GET {url}/api/kernels -> the VM's live kernel ids (Jupyter API).

    Used by session recovery to re-attach to a kernel that survived an API-side
    record loss. Failures (dead VM, auth) return [] — recovery is best-effort.
    """
    status, text = await net.http_request(
        "GET", f"{url.rstrip('/')}/api/kernels",
        headers={"X-Colab-Runtime-Proxy-Token": token, "X-Colab-Client-Agent": CLIENT_AGENT},
        params={"token": token},
    )
    if status < 200 or status >= 300:
        return []
    data = net.parse_json(text)
    if isinstance(data, list):
        return [k.get("id") for k in data if isinstance(k, dict) and k.get("id")]
    return []


def normalize_output(msg_type: str, content: dict) -> dict:
    if msg_type == "stream":
        return {"type": "stream", "name": content.get("name", "stdout"), "text": content.get("text", "")}
    if msg_type in ("execute_result", "display_data"):
        output = {"type": "result" if msg_type == "execute_result" else "display",
                  "data": content.get("data", {})}
        if msg_type == "execute_result":
            output["execution_count"] = content.get("execution_count")
        return output
    return {
        "type": "error",
        "ename": content.get("ename", "Error"),
        "evalue": content.get("evalue", ""),
        "traceback": content.get("traceback", []),
    }


def exit_code_from_outputs(outputs: list[dict]) -> int:
    """CPython SystemExit semantics, as in the Colab CLI.

    An error output with ename == "SystemExit" contributes ""/"None"/"0" -> 0,
    an integer string -> that int, anything else -> 1. Any other error -> 1.
    """
    code = 0
    for output in outputs:
        if output["type"] != "error":
            continue
        if output.get("ename") == "SystemExit":
            value = str(output.get("evalue", "")).strip()
            if value in ("", "None", "0"):
                continue
            try:
                contributed = int(value)
            except ValueError:
                contributed = 1
            if contributed != 0:
                code = contributed
        else:
            code = 1
    return code