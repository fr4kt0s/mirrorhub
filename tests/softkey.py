"""A software FIDO2 authenticator for tests (ES256 or Ed25519, attestation "none")."""

from __future__ import annotations

import base64
import hashlib
import json
import os
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ORIGIN = "https://testserver"


def b64(data: bytes) -> str:
    """Encode bytes as unpadded base64url."""
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _head(major: int, value: int) -> bytes:
    if value < 24:
        return bytes([major << 5 | value])
    for info, size in ((24, 1), (25, 2), (26, 4), (27, 8)):
        if value < 1 << (8 * size):
            return bytes([major << 5 | info]) + value.to_bytes(size, "big")
    raise ValueError("too large")


def cbor(value: Any) -> bytes:
    """Encode the CBOR subset WebAuthn uses."""
    if isinstance(value, bool) or value is None:
        return bytes([0xF5 if value is True else 0xF4 if value is False else 0xF6])
    if isinstance(value, int):
        return _head(0, value) if value >= 0 else _head(1, -1 - value)
    if isinstance(value, bytes):
        return _head(2, len(value)) + value
    if isinstance(value, str):
        data = value.encode()
        return _head(3, len(data)) + data
    if isinstance(value, list):
        return _head(4, len(value)) + b"".join(cbor(item) for item in value)
    if isinstance(value, dict):
        return _head(5, len(value)) + b"".join(cbor(k) + cbor(v) for k, v in value.items())
    raise TypeError(type(value))


class SoftKey:
    """A minimal FIDO2 authenticator."""

    def __init__(self, rp_id: str = "testserver", algorithm: str = "ES256") -> None:
        self.algorithm = algorithm
        self.ec_key = ec.generate_private_key(ec.SECP256R1())
        self.ed_key = ed25519.Ed25519PrivateKey.generate()
        self.credential_id = os.urandom(32)
        self.rp_id = rp_id
        self.count = 0

    def cose(self) -> bytes:
        """Return the public key in COSE form."""
        if self.algorithm == "EdDSA":
            raw = self.ed_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
            return cbor({1: 1, 3: -8, -1: 6, -2: raw})
        numbers = self.ec_key.public_key().public_numbers()
        return cbor(
            {
                1: 2,
                3: -7,
                -1: 1,
                -2: numbers.x.to_bytes(32, "big"),
                -3: numbers.y.to_bytes(32, "big"),
            }
        )

    def auth_data(self, flags: int, attested: bool = False, rp_id: str | None = None) -> bytes:
        """Return authenticator data, counting up the signature counter."""
        self.count += 1
        data = hashlib.sha256((rp_id or self.rp_id).encode()).digest() + bytes([flags])
        data += self.count.to_bytes(4, "big")
        if attested:
            data += bytes(range(16)) + len(self.credential_id).to_bytes(2, "big")
            data += self.credential_id + self.cose()
        return data

    @staticmethod
    def client_data(kind: str, challenge: str, origin: str) -> bytes:
        """Return client data JSON as the browser builds it."""
        return json.dumps(
            {"type": kind, "challenge": challenge, "origin": origin, "crossOrigin": False}
        ).encode()

    def create(
        self, options: dict[str, Any], *, uv: bool = True, origin: str = ORIGIN
    ) -> dict[str, Any]:
        """Answer navigator.credentials.create()."""
        client_data = self.client_data("webauthn.create", options["challenge"], origin)
        auth_data = self.auth_data(0x01 | 0x40 | (0x04 if uv else 0), attested=True)
        attestation = cbor({"fmt": "none", "attStmt": {}, "authData": auth_data})
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "attestationObject": b64(attestation),
                "transports": ["usb"],
            },
            "clientExtensionResults": {},
        }

    def sign(self, data: bytes) -> bytes:
        """Sign with the key's algorithm."""
        if self.algorithm == "EdDSA":
            return self.ed_key.sign(data)
        return self.ec_key.sign(data, ec.ECDSA(hashes.SHA256()))

    def get(
        self,
        options: dict[str, Any],
        *,
        uv: bool = True,
        origin: str = ORIGIN,
        rp_id: str | None = None,
    ) -> dict[str, Any]:
        """Answer navigator.credentials.get()."""
        client_data = self.client_data("webauthn.get", options["challenge"], origin)
        auth_data = self.auth_data(0x01 | (0x04 if uv else 0), rp_id=rp_id)
        signature = self.sign(auth_data + hashlib.sha256(client_data).digest())
        return {
            "id": b64(self.credential_id),
            "rawId": b64(self.credential_id),
            "type": "public-key",
            "response": {
                "clientDataJSON": b64(client_data),
                "authenticatorData": b64(auth_data),
                "signature": b64(signature),
                "userHandle": None,
            },
            "clientExtensionResults": {},
        }
