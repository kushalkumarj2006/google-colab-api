"""Request models for the API surface."""

import re
import time
from typing import Literal, Optional

from pydantic import BaseModel, field_validator

SESSION_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class CreateSessionRequest(BaseModel):
    hardware: Literal["cpu", "t4"] = "cpu"
    name: Optional[str] = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value):
        if value is not None and not SESSION_NAME_RE.match(value):
            raise ValueError("name must match ^[A-Za-z0-9_-]{1,32}$")
        return value


class _TimeoutRequest(BaseModel):
    """Shared idle-timeout field: max seconds between kernel messages."""

    timeout: Optional[float] = 30.0

    @field_validator("timeout")
    @classmethod
    def validate_timeout(cls, value):
        if value is not None and value < 0:
            raise ValueError("timeout must be >= 0 (0 = unlimited)")
        return value


class ExecRequest(_TimeoutRequest):
    code: str
    env: Optional[dict[str, str]] = None


class InstallRequest(BaseModel):
    packages: list[str]

    @field_validator("packages")
    @classmethod
    def validate_packages(cls, value):
        if not value:
            raise ValueError("packages must not be empty")
        return value


class UploadRequest(BaseModel):
    path: str
    content_b64: str


class ExecuteNotebookRequest(_TimeoutRequest):
    notebook: dict
    stop_on_error: bool = True

    @field_validator("notebook")
    @classmethod
    def validate_notebook(cls, value):
        if not isinstance(value.get("cells"), list):
            raise ValueError("notebook must be an ipynb object with a 'cells' list")
        return value


class RecoverRequest(BaseModel):
    adopt: bool = False


class AutomationRunRequest(_TimeoutRequest):
    code: str
    hardware: Literal["cpu", "t4"] = "cpu"


class AuthTokenRequest(BaseModel):
    code: str
    state: str


class DriveMountRequest(BaseModel):
    path: str = "/content/drive"
    force_remount: bool = False


class AuthCompleteRequest(BaseModel):
    code: str


class PasswordSetupRequest(BaseModel):
    """Client-derived password material (PBKDF2-HMAC-SHA256, 600k iterations,
    Web Crypto). ``derived`` is the KDF OUTPUT — never the plaintext password."""

    salt: str
    derived: str

    @field_validator("salt", "derived")
    @classmethod
    def validate_nonempty(cls, value):
        value = value.strip()
        if not value or len(value) > 256:
            raise ValueError("must be a non-empty string of at most 256 chars")
        return value


class LoginPrepRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def validate_email(cls, value):
        value = value.strip()
        if not value or "@" not in value or len(value) > 254:
            raise ValueError("must be a plausible email address")
        return value


class LoginRequest(LoginPrepRequest):
    derived: str

    @field_validator("derived")
    @classmethod
    def validate_derived(cls, value):
        value = value.strip()
        if not value or len(value) > 256:
            raise ValueError("must be a non-empty string of at most 256 chars")
        return value


class CreateKeyRequest(BaseModel):
    label: str = "default"
    expires_at: Optional[float] = None

    @field_validator("expires_at")
    @classmethod
    def validate_expiry(cls, value):
        if value is not None and value <= time.time():
            raise ValueError("expires_at must be in the future")
        return value

    @field_validator("label")
    @classmethod
    def validate_label(cls, value):
        value = value.strip()
        if not value or len(value) > 64:
            raise ValueError("label must be 1-64 chars")
        return value


class DeleteAccountRequest(BaseModel):
    derived: str

    @field_validator("derived")
    @classmethod
    def validate_derived(cls, value):
        value = value.strip()
        if not value or len(value) > 256:
            raise ValueError("must be a non-empty string of at most 256 chars")
        return value