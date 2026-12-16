"""Server-side pepper for account password verification.

The password KDF runs CLIENT-side (browser Web Crypto: PBKDF2-HMAC-SHA256,
600k iterations) — a server-side KDF cannot fit the Workers Free plan's
10 ms CPU/request budget (measured: ~0.1 ms per HMAC-SHA256 iteration in
Pyodide, HANDOFF §6 Phase-3 spike). The server stores only
HMAC-SHA256(pepper, client_derived); neither the plaintext password nor the
derived value is ever stored or logged. The pepper lives in the ``PEPPER``
Workers secret; ``get_pepper`` is the test seam (monkeypatch it).
"""

_pepper_cache: bytes | None = None


def get_pepper() -> bytes:
    global _pepper_cache
    if _pepper_cache is None:
        from workers import env

        pepper = env.PEPPER
        if not pepper:
            raise RuntimeError("PEPPER secret is not set on this worker.")
        _pepper_cache = pepper.encode("utf-8") if isinstance(pepper, str) else bytes(pepper)
    return _pepper_cache
