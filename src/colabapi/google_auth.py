"""Google OAuth2 for the API's own users (layer 1: CLI-style copy-paste flow).

Uses the same PUBLIC installed-app client the Colab CLI bundles. Embedded
client secrets for desktop/installed apps are not confidential by OAuth design;
the redirect URI below is registered only to this client id (any other client
gets redirect_uri_mismatch). ``access_type=offline`` + ``prompt=consent`` make
Google issue a refresh token so the service can act on the user's behalf.
"""

import base64
import hashlib
import secrets
from urllib.parse import urlencode

from . import net

CLIENT_ID = "764086051850-6qr4p6gpi6hn506pt8ejuq83di341hur.apps.googleusercontent.com"
CLIENT_SECRET = "d-FL95Q19q7MQmFpd7hHD0Ty"
REDIRECT_URI = "https://sdk.cloud.google.com/applicationdefaultauthcode.html"
AUTH_URL = "https://accounts.google.com/o/oauth2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

SCOPES = [
    "openid",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/colaboratory",
    "https://www.googleapis.com/auth/drive.file",
]


class AuthError(Exception):
    """Clean, user-safe auth failure message (never contains codes/secrets)."""


def generate_code_verifier() -> str:
    """RFC 7636 verifier: 43 URL-safe chars (token_urlsafe(32) -> 43 chars)."""
    return secrets.token_urlsafe(32)


def code_challenge_from(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def build_auth_url(state: str) -> tuple[str, str]:
    """Return (auth_url, code_verifier). The verifier must be stored with the
    state nonce and passed to exchange_code.

    PKCE is REQUIRED for this client: without code_challenge Google rejects the
    consent request (observed 2026-12-16: "Access blocked / redirect_uri_mismatch"
    in the browser; GET-only probe shows the request never reaches the sign-in
    form). google-auth-oauthlib — used by the Colab CLI — always sends PKCE,
    which is why its flow works.
    """
    code_verifier = generate_code_verifier()
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": REDIRECT_URI,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "token_usage": "remote",
        "state": state,
        "code_challenge": code_challenge_from(code_verifier),
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urlencode(params)}", code_verifier


async def _token_post(payload: dict) -> dict:
    status, text = await net.http_request("POST", TOKEN_URL, json_body=payload)
    data = net.parse_json(text) or {}
    if status != 200 or "access_token" not in data:
        description = data.get("error_description") or data.get("error") or f"HTTP {status}"
        raise AuthError(f"Google token endpoint failed: {description}")
    return data


async def exchange_code(code: str, code_verifier: str) -> dict:
    return await _token_post(
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": REDIRECT_URI,
        }
    )


async def refresh(refresh_token: str) -> dict:
    if not refresh_token:
        raise AuthError("No refresh token stored; please re-authenticate via /auth/url")
    return await _token_post(
        {
            "client_id": CLIENT_ID,
            "client_secret": CLIENT_SECRET,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    )


async def tokeninfo(access_token: str) -> dict:
    status, text = await net.http_request("GET", TOKENINFO_URL, params={"access_token": access_token})
    data = net.parse_json(text) or {}
    if status != 200:
        raise AuthError(f"tokeninfo failed: HTTP {status}")
    return data