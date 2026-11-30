"""WebAuthn checks without the web application (mirrorhub.security.fido2)."""

from __future__ import annotations

from typing import Any

import pytest

from mirrorhub.security import fido2
from softkey import ORIGIN, SoftKey, b64, cbor

RP = "testserver"


def _register(key: SoftKey, **changes: Any) -> tuple[fido2.Registered, bytes]:
    challenge = fido2.new_challenge()
    options = fido2.registration_options(
        rp_id=RP,
        rp_name="MirrorHub",
        user_id=b"admin-1",
        user_name="admin",
        challenge=challenge,
        exclude=[],
        timeout_ms=1000,
    )
    credential = key.create(options, **changes)
    return (
        fido2.verify_registration(credential, challenge=challenge, rp_id=RP, origin=ORIGIN),
        challenge,
    )


def _login(
    key: SoftKey, stored: fido2.Registered, count: int, uv: bool = True, **changes: Any
) -> int:
    challenge = fido2.new_challenge()
    options = fido2.authentication_options(
        rp_id=RP,
        challenge=challenge,
        allow=[(b64(stored.credential_id), ["usb"])],
        user_verification=uv,
        timeout_ms=1000,
    )
    credential = key.get(options, **changes)
    return fido2.verify_authentication(
        credential,
        challenge=challenge,
        rp_id=RP,
        origin=ORIGIN,
        public_key=stored.public_key,
        sign_count=count,
        user_verification=uv,
    )


@pytest.mark.parametrize("algorithm", ["ES256", "EdDSA"])
def test_register_and_log_in(algorithm: str) -> None:
    key = SoftKey(algorithm=algorithm)
    stored, _challenge = _register(key)
    assert stored.credential_id == key.credential_id
    assert stored.algorithm == (fido2.ES256 if algorithm == "ES256" else fido2.EDDSA)
    assert stored.aaguid == "00010203-0405-0607-0809-0a0b0c0d0e0f"
    assert stored.sign_count == 1
    assert _login(key, stored, stored.sign_count) == 2


def test_registration_checks() -> None:
    with pytest.raises(fido2.WebAuthnError, match="PIN"):
        _register(SoftKey(), uv=False)
    with pytest.raises(fido2.WebAuthnError, match="origin"):
        _register(SoftKey(), origin="https://evil.example")
    key = SoftKey()
    challenge = fido2.new_challenge()
    credential = key.create({"challenge": b64(fido2.new_challenge())})
    with pytest.raises(fido2.WebAuthnError, match="challenge"):
        fido2.verify_registration(credential, challenge=challenge, rp_id=RP, origin=ORIGIN)
    credential = key.create({"challenge": b64(challenge)})
    with pytest.raises(fido2.WebAuthnError, match="another site"):
        fido2.verify_registration(credential, challenge=challenge, rp_id="other", origin=ORIGIN)
    credential = key.create({"challenge": b64(challenge)})
    credential["rawId"] = b64(b"something else")
    with pytest.raises(fido2.WebAuthnError, match="credential id"):
        fido2.verify_registration(credential, challenge=challenge, rp_id=RP, origin=ORIGIN)


def test_login_checks() -> None:
    key = SoftKey()
    stored, _challenge = _register(key)
    with pytest.raises(fido2.WebAuthnError, match="PIN"):
        _login_without_pin(key, stored)
    assert _login(key, stored, 1, uv=False) > 1  # second factor: touch is enough
    with pytest.raises(fido2.WebAuthnError, match="origin"):
        _login(key, stored, 1, origin="https://evil.example")
    with pytest.raises(fido2.WebAuthnError, match="another site"):
        _login(key, stored, 1, rp_id="other")
    with pytest.raises(fido2.WebAuthnError, match="counter"):
        _login(key, stored, 1000)  # a clone would lag behind
    other = SoftKey()
    with pytest.raises(fido2.WebAuthnError, match="signature"):
        _login(other, stored, 0)


def _login_without_pin(key: SoftKey, stored: fido2.Registered) -> int:
    challenge = fido2.new_challenge()
    credential = key.get({"challenge": b64(challenge)}, uv=False)
    return fido2.verify_authentication(
        credential,
        challenge=challenge,
        rp_id=RP,
        origin=ORIGIN,
        public_key=stored.public_key,
        sign_count=0,
        user_verification=True,
    )


def test_cbor_and_keys() -> None:
    value = {"a": [1, -1, b"x", None, True, False], 2: {"n": 70000}}
    assert fido2.cbor_decode(cbor(value)) == (value, len(cbor(value)))
    with pytest.raises(fido2.WebAuthnError, match="truncated"):
        fido2.cbor_decode(cbor(b"abc")[:-1])
    with pytest.raises(fido2.WebAuthnError, match="unsupported key algorithm"):
        fido2.check_public_key(cbor({1: 2, 3: -35}))
    with pytest.raises(fido2.WebAuthnError, match="invalid P-256"):
        fido2.check_public_key(cbor({1: 2, 3: -7, -1: 1, -2: b"x", -3: b"y"}))
    with pytest.raises(fido2.WebAuthnError):
        fido2.check_public_key(cbor({1: 2, 3: -7, -1: 1, -2: bytes(32), -3: bytes(32)}))
    with pytest.raises(fido2.WebAuthnError, match="base64url"):
        fido2.unb64url(5)
