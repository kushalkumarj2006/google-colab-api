"""Single HTTP seam for all outbound requests.

Production uses ``workers.fetch`` (lazy import: the ``workers`` module requires
the Pyodide runtime and cannot be imported on CPython, which keeps this module
importable in unit tests where ``http_request`` is monkeypatched).
"""

import json
from urllib.parse import urlencode

XSSI_PREFIX = ")]}'\n"


class HttpError(Exception):
    """Network-level failure (DNS, TLS, connection reset, platform timeout)."""


async def http_request(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    json_body: object | None = None,
    params: dict | None = None,
    body: str | None = None,
) -> tuple[int, str]:
    """Perform an HTTP request; return (status_code, response_text).

    ``json_body`` is serialized as JSON with a matching Content-Type header.
    ``body`` is a raw pre-serialized body (used with an explicit Content-Type
    header, e.g. multipart form data) and takes precedence over ``json_body``.
    A bodyless POST gets ``"{}"`` because some Google frontend edges reject
    body-less POSTs with 411 Length Required (same workaround the CLI uses).
    """
    if params:
        url = url + ("&" if "?" in url else "?") + urlencode(params)

    from workers import fetch

    kwargs: dict = {"method": method, "headers": dict(headers or {})}
    if body is not None:
        kwargs["body"] = body
    elif json_body is not None:
        kwargs["headers"]["Content-Type"] = "application/json"
        kwargs["body"] = json.dumps(json_body)
    elif method == "POST":
        kwargs["body"] = "{}"

    try:
        resp = await fetch(url, **kwargs)
    except Exception as exc:
        raise HttpError(str(exc)) from exc

    text = await resp.text()
    return resp.status, text


def parse_json(text: str) -> object:
    """Parse a Google JSON response, stripping the XSSI guard prefix."""
    if text.startswith(XSSI_PREFIX):
        text = text[len(XSSI_PREFIX) :]
    text = text.strip()
    if not text:
        return None
    return json.loads(text)