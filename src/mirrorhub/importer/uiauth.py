"""Login data of the importer web UI: password hash, login mode, security keys.

Stored in ``<state_dir>/ui-auth/auth.json`` (mode 0600, written atomically; a
directory, so ``*.json`` in the state directory stays one file per repository), set with
``ui-auth password`` on the command line or the UI's *Security* page:

- ``password``: scrypt hash (salt, N, r, p); the password itself is never stored.
  Without it, the environment variable MIRRORHUB_IMPORTER_UI_PASSWORD is the
  fallback (plain text, as before 0.10.1).
- ``mode``: ``password-or-key`` (default: either logs in) or ``password-and-key``
  (the password, then a security key).
- ``keys``: registered FIDO2 security keys (credential id, COSE public key, signature
  counter, name, dates). Checking them needs ``cryptography`` (Docker image, or the
  host's python3-cryptography); this module itself is standard library only.

Every reader loads the file again, so a change from the command line applies to a
running UI at its next login.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DIRECTORY = "ui-auth"
FILE_NAME = "auth.json"
MODES = ("password-or-key", "password-and-key")
MIN_PASSWORD = 12
MAX_PASSWORD = 1024
MAX_KEYS = 20
MAX_NAME = 64

# scrypt with 64 MiB of memory (N=2**16, r=8): about 0.1-0.3 s per check.
SCRYPT_N = 2**16
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_MAXMEM = 128 * 1024 * 1024


class AuthError(ValueError):
    """Invalid login data or input; the message is meant for the user."""


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def now() -> str:
    """Return the current time as ISO 8601 UTC (seconds)."""
    return datetime.now(UTC).replace(microsecond=0).isoformat()


@dataclass
class Key:
    """A registered security key."""

    id: str  # credential id, base64url
    name: str
    public_key: str  # COSE key, base64url
    sign_count: int = 0
    algorithm: int = 0
    aaguid: str = ""
    transports: list[str] = field(default_factory=list)
    created: str = ""
    last_used: str = ""


@dataclass
class AuthData:
    """Contents of auth.json."""

    password: dict[str, Any] | None = None
    mode: str = MODES[0]
    keys: list[Key] = field(default_factory=list)
    user_id: str = ""  # WebAuthn user handle, random, base64url

    def key(self, credential_id: str) -> Key | None:
        """Return the key with this credential id (base64url), if registered."""
        for key in self.keys:
            if hmac.compare_digest(key.id, credential_id):
                return key
        return None


def hash_password(password: str) -> dict[str, Any]:
    """Return the stored form of a password (scrypt); AuthError if unsuitable."""
    check_new_password(password)
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=SCRYPT_N, r=SCRYPT_R, p=SCRYPT_P, maxmem=SCRYPT_MAXMEM
    )
    return {
        "scheme": "scrypt",
        "n": SCRYPT_N,
        "r": SCRYPT_R,
        "p": SCRYPT_P,
        "salt": _b64(salt),
        "hash": _b64(digest),
        "set": now(),
    }


def check_new_password(password: str) -> None:
    """AuthError if a new password is too short or too long."""
    if len(password) < MIN_PASSWORD:
        raise AuthError(f"the password needs at least {MIN_PASSWORD} characters")
    if len(password) > MAX_PASSWORD:
        raise AuthError("the password is too long")


def verify_password(stored: dict[str, Any], password: str) -> bool:
    """Compare a password with its stored form (constant time)."""
    if len(password) > MAX_PASSWORD or stored.get("scheme") != "scrypt":
        return False
    try:
        n, r, p = int(stored["n"]), int(stored["r"]), int(stored["p"])
        salt, expected = _unb64(str(stored["salt"])), _unb64(str(stored["hash"]))
        if not (2 <= n <= 2**20 and 1 <= r <= 32 and 1 <= p <= 16):
            return False
        digest = hashlib.scrypt(
            password.encode(), salt=salt, n=n, r=r, p=p, maxmem=SCRYPT_MAXMEM, dklen=len(expected)
        )
    except (KeyError, TypeError, ValueError):
        return False
    return hmac.compare_digest(digest, expected)


class AuthStore:
    """Reads and writes ``<state_dir>/ui-auth/auth.json``."""

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / DIRECTORY / FILE_NAME

    def load(self) -> AuthData:
        """Return the login data; empty if the file does not exist."""
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return AuthData()
        except (OSError, ValueError) as exc:
            raise AuthError(f"cannot read {self.path}: {exc}") from exc
        if not isinstance(raw, dict):
            raise AuthError(f"{self.path} is not a JSON object")
        password = raw.get("password")
        mode = raw.get("mode")
        keys = []
        for entry in raw.get("keys") or []:
            if isinstance(entry, dict):
                known = {name: entry[name] for name in Key.__dataclass_fields__ if name in entry}
                try:
                    keys.append(Key(**known))
                except TypeError:
                    continue
        return AuthData(
            password=password if isinstance(password, dict) else None,
            mode=mode if mode in MODES else MODES[0],
            keys=keys,
            user_id=str(raw.get("user_id") or ""),
        )

    def save(self, data: AuthData) -> None:
        """Write the login data atomically, readable only by the owner."""
        if not data.user_id:
            data.user_id = _b64(secrets.token_bytes(16))
        document = {
            "version": 1,
            "password": data.password,
            "mode": data.mode,
            "user_id": data.user_id,
            "keys": [asdict(key) for key in data.keys],
        }
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = self.path.with_name(f".{FILE_NAME}.{os.getpid()}.{secrets.token_hex(4)}")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(document, handle, indent=1, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
