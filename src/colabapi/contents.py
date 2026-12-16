"""Jupyter Contents API client for VM file management.

Error messages deliberately never include the request URL: it carries the
runtime-proxy token as a query parameter (token-leak prevention, per the CLI's
security rule).
"""

import base64
import json
from urllib.parse import quote

from . import net

REQUEST_TIMEOUT_NOTE = "(30, 300)"


class ContentsError(Exception):
    def __init__(self, message: str, status: int = 502):
        super().__init__(message)
        self.message = message
        self.status = status


class ContentsNotFoundError(ContentsError):
    def __init__(self, path: str):
        super().__init__(f"File or directory not found: {path}", status=404)


class ContentsClient:
    def __init__(self, url: str, token: str):
        self.base = url.rstrip("/")
        self.token = token

    async def _request(self, method: str, path: str, json_body: object | None = None):
        clean = path.strip("/")
        url = f"{self.base}/api/contents/{quote(clean, safe='/')}"
        params = {"authuser": "0", "colab-runtime-proxy-token": self.token}
        try:
            status, text = await net.http_request(
                method, url, params=params, json_body=json_body
            )
        except net.HttpError as exc:
            raise ContentsError(f"Request failed ({type(exc).__name__}) for {method} {path}") from exc
        if status == 404:
            raise ContentsNotFoundError(path)
        if status < 200 or status >= 300:
            raise ContentsError(f"HTTP {status} for {method} {path}", status=502)
        if method == "DELETE" or not text.strip():
            return None
        return json.loads(text)

    async def list_dir(self, path: str):
        return await self._request("GET", path)

    async def rm(self, path: str):
        return await self._request("DELETE", path)

    async def upload(self, content_b64: str, remote_path: str):
        clean = remote_path.strip("/")
        name = clean.rsplit("/", 1)[-1]
        return await self._request("PUT", remote_path, json_body={
            "name": name,
            "path": clean,
            "type": "file",
            "format": "base64",
            "content": content_b64,
            "chunk": 1,
        })

    async def download(self, remote_path: str) -> bytes:
        data = await self._download_with_content(remote_path)
        if isinstance(data, dict):
            if data.get("type") == "directory":
                raise ContentsError(f"{remote_path} is a directory", status=400)
            fmt = data.get("format", "text")
            content = data.get("content", "")
            if fmt == "base64":
                return base64.b64decode(content)
            if fmt == "json":
                return json.dumps(content, indent=2).encode("utf-8")
            return str(content).encode("utf-8")
        return b""

    async def _download_with_content(self, remote_path: str):
        clean = remote_path.strip("/")
        url = f"{self.base}/api/contents/{quote(clean, safe='/')}"
        params = {"authuser": "0", "colab-runtime-proxy-token": self.token, "content": "1"}
        try:
            status, text = await net.http_request("GET", url, params=params)
        except net.HttpError as exc:
            raise ContentsError(f"Request failed ({type(exc).__name__}) for GET {remote_path}") from exc
        if status == 404:
            raise ContentsNotFoundError(remote_path)
        if status < 200 or status >= 300:
            raise ContentsError(f"HTTP {status} for GET {remote_path}", status=502)
        return json.loads(text) if text.strip() else None