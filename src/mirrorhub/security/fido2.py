"""WebAuthn (FIDO2) ceremonies for security key logins, on top of ``cryptography``.

Only what MirrorHub needs, without further dependencies:

- Options for ``navigator.credentials.create()`` / ``.get()`` as JSON-ready dicts with
  base64url fields (the browser script converts them to ArrayBuffers).
- Registration: client data (type, challenge, origin), authenticator data (relying
  party hash, user present, user verified if required, attested credential), the
  credential's public key (COSE: ES256, EdDSA/Ed25519, RS256). Attestation is
  requested as "none" and not evaluated: the key is trusted because the admin, logged
  in and having re-entered the password, registers it.
- Authentication: client data, authenticator data, signature over
  ``authenticatorData || SHA-256(clientDataJSON)``, signature counter (a counter that
  does not grow, while either value is non-zero, points to a cloned key).

A minimal CBOR decoder reads the attestation object and COSE keys (definite lengths,
the types those structures use).
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import struct
from dataclasses import dataclass
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa

ES256 = -7
EDDSA = -8
RS256 = -257
ALGORITHMS = (ES256, EDDSA, RS256)

FLAG_UP = 0x01  # user present (touch)
FLAG_UV = 0x04  # user verified (PIN)
FLAG_AT = 0x40  # attested credential data included
FLAG_ED = 0x80  # extension data included

CHALLENGE_BYTES = 32
MAX_CREDENTIAL_ID = 1023  # WebAuthn: at most 1023 bytes


class WebAuthnError(ValueError):
    """A response that does not verify; the message says why."""


# ---- encoding -------------------------------------------------------------------------


def b64url(data: bytes) -> str:
    """Encode bytes as unpadded base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(value: object) -> bytes:
    """Decode unpadded base64url; WebAuthnError if it is not a valid string."""
    if not isinstance(value, str):
        raise WebAuthnError("expected a base64url string")
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except (ValueError, TypeError) as exc:
        raise WebAuthnError("invalid base64url") from exc


def new_challenge() -> bytes:
    """Return a fresh random challenge."""
    return secrets.token_bytes(CHALLENGE_BYTES)


# ---- CBOR (decoding only) -------------------------------------------------------------


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.pos = 0

    def take(self, count: int) -> bytes:
        if count < 0 or self.pos + count > len(self.data):
            raise WebAuthnError("truncated CBOR")
        chunk = self.data[self.pos : self.pos + count]
        self.pos += count
        return chunk

    def argument(self, info: int) -> int:
        if info < 24:
            return info
        sizes = {24: 1, 25: 2, 26: 4, 27: 8}
        if info not in sizes:
            raise WebAuthnError("unsupported CBOR length")
        return int.from_bytes(self.take(sizes[info]), "big")

    def item(self, depth: int = 0) -> Any:
        if depth > 16:
            raise WebAuthnError("CBOR nested too deeply")
        initial = self.take(1)[0]
        major, info = initial >> 5, initial & 0x1F
        if major == 7:
            simple = {20: False, 21: True, 22: None}
            if info in simple:
                return simple[info]
            raise WebAuthnError("unsupported CBOR simple value")
        value = self.argument(info)
        if major == 0:
            return value
        if major == 1:
            return -1 - value
        if major == 2:
            return self.take(value)
        if major == 3:
            try:
                return self.take(value).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise WebAuthnError("invalid CBOR text") from exc
        if major == 4:
            return [self.item(depth + 1) for _ in range(value)]
        if major == 5:
            result: dict[Any, Any] = {}
            for _ in range(value):
                key = self.item(depth + 1)
                if not isinstance(key, (int, str)):
                    raise WebAuthnError("unsupported CBOR map key")
                result[key] = self.item(depth + 1)
            return result
        raise WebAuthnError("unsupported CBOR type")


def cbor_decode(data: bytes) -> tuple[Any, int]:
    """Decode one CBOR item; return it and the number of bytes it used."""
    reader = _Reader(data)
    value = reader.item()
    return value, reader.pos


# ---- COSE keys ------------------------------------------------------------------------


def _cose(public_key: bytes) -> dict[int, Any]:
    key, _used = cbor_decode(public_key)
    if not isinstance(key, dict):
        raise WebAuthnError("the public key is not a COSE key")
    return key


def check_public_key(public_key: bytes) -> int:
    """Check a COSE public key; return its algorithm."""
    key = _cose(public_key)
    algorithm = key.get(3)
    if algorithm == ES256:
        if key.get(1) != 2 or key.get(-1) != 1:
            raise WebAuthnError("ES256 needs an EC2 key on P-256")
        x, y = key.get(-2), key.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
            raise WebAuthnError("invalid P-256 key")
        try:
            ec.EllipticCurvePublicNumbers(
                int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()
            ).public_key()
        except ValueError as exc:
            raise WebAuthnError("invalid P-256 key") from exc
    elif algorithm == EDDSA:
        x = key.get(-2)
        if key.get(1) != 1 or key.get(-1) != 6 or not isinstance(x, bytes) or len(x) != 32:
            raise WebAuthnError("EdDSA needs an Ed25519 key")
    elif algorithm == RS256:
        n, e = key.get(-1), key.get(-2)
        if key.get(1) != 3 or not isinstance(n, bytes) or not isinstance(e, bytes):
            raise WebAuthnError("invalid RSA key")
        if len(n) < 256:
            raise WebAuthnError("RSA keys need at least 2048 bits")
    else:
        raise WebAuthnError(f"unsupported key algorithm {algorithm!r}")
    return int(algorithm)


def _verify(public_key: bytes, signature: bytes, data: bytes) -> None:
    key = _cose(public_key)
    algorithm = key.get(3)
    try:
        if algorithm == ES256:
            ec.EllipticCurvePublicNumbers(
                int.from_bytes(key[-2], "big"), int.from_bytes(key[-3], "big"), ec.SECP256R1()
            ).public_key().verify(signature, data, ec.ECDSA(hashes.SHA256()))
        elif algorithm == EDDSA:
            ed25519.Ed25519PublicKey.from_public_bytes(key[-2]).verify(signature, data)
        elif algorithm == RS256:
            rsa.RSAPublicNumbers(
                int.from_bytes(key[-2], "big"), int.from_bytes(key[-1], "big")
            ).public_key().verify(signature, data, padding.PKCS1v15(), hashes.SHA256())
        else:
            raise WebAuthnError(f"unsupported key algorithm {algorithm!r}")
    except InvalidSignature as exc:
        raise WebAuthnError("the signature does not verify") from exc
    except (KeyError, TypeError, ValueError) as exc:
        raise WebAuthnError(f"invalid public key or signature: {exc}") from exc


# ---- options --------------------------------------------------------------------------


def _descriptors(credentials: list[tuple[str, list[str]]]) -> list[dict[str, Any]]:
    out = []
    for credential_id, transports in credentials:
        entry: dict[str, Any] = {"type": "public-key", "id": credential_id}
        if transports:
            entry["transports"] = transports
        out.append(entry)
    return out


def registration_options(
    *,
    rp_id: str,
    rp_name: str,
    user_id: bytes,
    user_name: str,
    challenge: bytes,
    exclude: list[tuple[str, list[str]]],
    timeout_ms: int,
) -> dict[str, Any]:
    """Return options for navigator.credentials.create() (user verification required)."""
    return {
        "rp": {"id": rp_id, "name": rp_name},
        "user": {"id": b64url(user_id), "name": user_name, "displayName": user_name},
        "challenge": b64url(challenge),
        "pubKeyCredParams": [{"type": "public-key", "alg": alg} for alg in ALGORITHMS],
        "timeout": timeout_ms,
        "excludeCredentials": _descriptors(exclude),
        "authenticatorSelection": {
            "residentKey": "discouraged",
            "requireResidentKey": False,
            "userVerification": "required",
        },
        "attestation": "none",
    }


def authentication_options(
    *,
    rp_id: str,
    challenge: bytes,
    allow: list[tuple[str, list[str]]],
    user_verification: bool,
    timeout_ms: int,
) -> dict[str, Any]:
    """Return options for navigator.credentials.get()."""
    return {
        "challenge": b64url(challenge),
        "timeout": timeout_ms,
        "rpId": rp_id,
        "allowCredentials": _descriptors(allow),
        "userVerification": "required" if user_verification else "discouraged",
    }


# ---- verification ---------------------------------------------------------------------


@dataclass(frozen=True)
class AuthenticatorData:
    """The parsed authenticator data of a response."""

    rp_id_hash: bytes
    flags: int
    sign_count: int
    aaguid: bytes = b""
    credential_id: bytes = b""
    public_key: bytes = b""


def parse_authenticator_data(data: bytes) -> AuthenticatorData:
    """Parse authenticator data (with attested credential data if flagged)."""
    if len(data) < 37:
        raise WebAuthnError("authenticator data too short")
    rp_id_hash, flags = data[:32], data[32]
    (sign_count,) = struct.unpack(">I", data[33:37])
    if not flags & FLAG_AT:
        return AuthenticatorData(rp_id_hash, flags, sign_count)
    if len(data) < 55:
        raise WebAuthnError("attested credential data too short")
    aaguid = data[37:53]
    (length,) = struct.unpack(">H", data[53:55])
    if length == 0 or length > MAX_CREDENTIAL_ID or len(data) < 55 + length:
        raise WebAuthnError("invalid credential id")
    credential_id = data[55 : 55 + length]
    _key, used = cbor_decode(data[55 + length :])
    public_key = data[55 + length : 55 + length + used]
    return AuthenticatorData(rp_id_hash, flags, sign_count, aaguid, credential_id, public_key)


def _client_data(response: dict[str, Any], kind: str, challenge: bytes, origin: str) -> bytes:
    raw = unb64url(response.get("clientDataJSON"))
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise WebAuthnError("client data is not JSON") from exc
    if not isinstance(data, dict) or data.get("type") != kind:
        raise WebAuthnError(f"client data type is not {kind}")
    if not secrets.compare_digest(unb64url(data.get("challenge")), challenge):
        raise WebAuthnError("the challenge does not match")
    if data.get("origin") != origin:
        raise WebAuthnError(f"unexpected origin {data.get('origin')!r}")
    if data.get("crossOrigin") is True:
        raise WebAuthnError("cross-origin requests are not accepted")
    return raw


def _check_flags(auth: AuthenticatorData, rp_id: str, user_verification: bool) -> None:
    if not secrets.compare_digest(auth.rp_id_hash, hashlib.sha256(rp_id.encode()).digest()):
        raise WebAuthnError("the response is for another site")
    if not auth.flags & FLAG_UP:
        raise WebAuthnError("the key was not touched")
    if user_verification and not auth.flags & FLAG_UV:
        raise WebAuthnError("the key's PIN was not verified")


def _response(credential: dict[str, Any]) -> dict[str, Any]:
    if credential.get("type") != "public-key":
        raise WebAuthnError("not a public key credential")
    response = credential.get("response")
    if not isinstance(response, dict):
        raise WebAuthnError("the credential has no response")
    return response


@dataclass(frozen=True)
class Registered:
    """A verified registration: what to store about the new key."""

    credential_id: bytes
    public_key: bytes
    sign_count: int
    aaguid: str
    algorithm: int


def verify_registration(
    credential: dict[str, Any],
    *,
    challenge: bytes,
    rp_id: str,
    origin: str,
    user_verification: bool = True,
) -> Registered:
    """Verify the answer of navigator.credentials.create()."""
    response = _response(credential)
    _client_data(response, "webauthn.create", challenge, origin)
    attestation, _used = cbor_decode(unb64url(response.get("attestationObject")))
    if not isinstance(attestation, dict) or not isinstance(attestation.get("authData"), bytes):
        raise WebAuthnError("invalid attestation object")
    auth = parse_authenticator_data(attestation["authData"])
    _check_flags(auth, rp_id, user_verification)
    if not auth.credential_id:
        raise WebAuthnError("the response has no new credential")
    if unb64url(credential.get("rawId")) != auth.credential_id:
        raise WebAuthnError("the credential id does not match")
    algorithm = check_public_key(auth.public_key)
    aaguid = auth.aaguid.hex()
    return Registered(
        credential_id=auth.credential_id,
        public_key=auth.public_key,
        sign_count=auth.sign_count,
        aaguid=f"{aaguid[:8]}-{aaguid[8:12]}-{aaguid[12:16]}-{aaguid[16:20]}-{aaguid[20:]}",
        algorithm=algorithm,
    )


def verify_authentication(
    credential: dict[str, Any],
    *,
    challenge: bytes,
    rp_id: str,
    origin: str,
    public_key: bytes,
    sign_count: int,
    user_verification: bool,
) -> int:
    """Verify the answer of navigator.credentials.get(); return the new sign count."""
    response = _response(credential)
    client_data = _client_data(response, "webauthn.get", challenge, origin)
    authenticator_data = unb64url(response.get("authenticatorData"))
    auth = parse_authenticator_data(authenticator_data)
    _check_flags(auth, rp_id, user_verification)
    signature = unb64url(response.get("signature"))
    _verify(public_key, signature, authenticator_data + hashlib.sha256(client_data).digest())
    if (auth.sign_count or sign_count) and auth.sign_count <= sign_count:
        raise WebAuthnError("the signature counter did not increase (cloned key?)")
    return auth.sign_count
