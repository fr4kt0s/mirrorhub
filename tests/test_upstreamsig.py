"""Tests for mirrorhub.upstreamsig: gpgv verification of upstream Release files."""

from __future__ import annotations

import os
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from mirrorhub import upstreamsig
from mirrorhub.upstreamsig import Signature, Status, parse_status, verify_release

RELEASE = """\
Origin: Test
Suite: noble
Date: Sat, 05 Dec 2026 10:00:00 UTC
Valid-Until: Sat, 12 Dec 2026 10:00:00 +0000
SHA256:
 0000000000000000000000000000000000000000000000000000000000000000 0 main/binary-amd64/Packages
"""

needs_gpg = pytest.mark.skipif(
    shutil.which("gpg") is None or shutil.which("gpgv") is None, reason="needs gpg and gpgv"
)


class Signer:
    """A throw-away GNUPGHOME with signing keys (fingerprints of the three test keys)."""

    def __init__(self, home: Path) -> None:
        self.home = home
        home.mkdir(mode=0o700)
        self.good = ""
        self.other = ""
        self.old = ""

    def gpg(self, *args: str, data: bytes | None = None) -> bytes:
        env = {**os.environ, "GNUPGHOME": str(self.home), "LC_ALL": "C"}
        return subprocess.run(
            ["gpg", "--batch", "--quiet", "--passphrase", "", "--pinentry-mode", "loopback", *args],
            input=data,
            capture_output=True,
            env=env,
            check=True,
        ).stdout

    def new_key(self, email: str, *, faked_time: str | None = None, expire: str = "never") -> str:
        extra = ["--faked-system-time", faked_time] if faked_time else []
        self.gpg(*extra, "--quick-gen-key", f"Test <{email}>", "ed25519", "sign", expire)
        listing = self.gpg("--with-colons", "--list-keys", email).decode()
        return next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr"))

    def export(self, path: Path, *emails: str) -> Path:
        path.write_bytes(self.gpg("--export", *emails))
        return path

    def clearsign(self, text: str, *users: str, faked_time: str | None = None) -> bytes:
        extra = ["--faked-system-time", faked_time] if faked_time else []
        signers = [arg for user in users for arg in ("--local-user", user)]
        return self.gpg(*extra, *signers, "--clearsign", data=text.encode())

    def detach_sign(self, data: bytes, user: str) -> bytes:
        return self.gpg("--local-user", user, "--armor", "--detach-sign", data=data)


@pytest.fixture(scope="module")
def signer(tmp_path_factory: pytest.TempPathFactory) -> Signer:
    if shutil.which("gpg") is None or shutil.which("gpgv") is None:
        pytest.skip("needs gpg and gpgv")
    signer = Signer(tmp_path_factory.mktemp("gpg") / "home")
    signer.good = signer.new_key("good@example.org")
    signer.other = signer.new_key("other@example.org")
    signer.old = signer.new_key("old@example.org", faked_time="20200101T000000", expire="1d")
    return signer


def _tree(tmp_path: Path, files: dict[str, bytes]) -> Path:
    root = tmp_path / "repo"
    for relative, data in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


@needs_gpg
def test_clear_signed_inrelease_is_valid(signer: Signer, tmp_path: Path) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org")
    root = _tree(tmp_path, {"dists/noble/InRelease": signer.clearsign(RELEASE, "good@example.org")})
    result = verify_release(root, "dists/noble/InRelease", keyring, {signer.good})
    assert result.ok, result.reason
    assert result.fingerprints == (signer.good,)
    assert result.text is not None and result.text.startswith("Origin: Test\n")
    assert result.date == datetime(2026, 12, 5, 10, tzinfo=UTC)
    assert result.valid_until == datetime(2026, 12, 12, 10, tzinfo=UTC)
    assert not result.any_key
    assert result.summary()["date"] == "2026-12-05T10:00:00Z"


@needs_gpg
def test_text_outside_the_signature_never_reaches_the_caller(
    signer: Signer, tmp_path: Path
) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org")
    signed = signer.clearsign(RELEASE, "good@example.org")
    injected = b"Injected-Before: yes\n\n" + signed + b"\nInjected-After: yes\n"
    root = _tree(tmp_path, {"InRelease": injected})
    result = verify_release(root, "InRelease", keyring, {signer.good})
    assert result.ok
    assert result.text is not None and "Injected" not in result.text


@needs_gpg
def test_changed_text_is_a_bad_signature(signer: Signer, tmp_path: Path) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org")
    signed = signer.clearsign(RELEASE, "good@example.org").replace(b"Suite: noble", b"Suite: nobel")
    root = _tree(tmp_path, {"InRelease": signed})
    result = verify_release(root, "InRelease", keyring)
    assert result.status is Status.SIGNATURE
    assert "bad signature" in result.reason
    assert result.text is None


@needs_gpg
def test_detached_release_gpg(signer: Signer, tmp_path: Path) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org")
    data = RELEASE.encode()
    root = _tree(
        tmp_path,
        {
            "dists/s/Release": data,
            "dists/s/Release.gpg": signer.detach_sign(data, "good@example.org"),
        },
    )
    result = verify_release(root, "dists/s/Release", keyring, {signer.good})
    assert result.ok, result.reason
    assert result.text == RELEASE

    (root / "dists/s/Release").write_bytes(data + b"Extra: x\n")
    assert verify_release(root, "dists/s/Release", keyring).status is Status.SIGNATURE


def test_release_without_signature_is_unsigned(tmp_path: Path) -> None:
    root = _tree(tmp_path, {"dists/s/Release": RELEASE.encode()})
    result = verify_release(root, "dists/s/Release", tmp_path / "none.gpg")
    assert result.status is Status.UNSIGNED
    assert "Release.gpg" in result.reason
    assert result.date == datetime(2026, 12, 5, 10, tzinfo=UTC)  # for freshness checks
    assert len(result.sha256) == 64


@needs_gpg
def test_key_not_in_keyring(signer: Signer, tmp_path: Path) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org")
    root = _tree(tmp_path, {"InRelease": signer.clearsign(RELEASE, "other@example.org")})
    result = verify_release(root, "InRelease", keyring)
    assert result.status is Status.SIGNATURE
    assert "key not in the keyring" in result.reason
    assert signer.other in result.reason


@needs_gpg
def test_key_in_keyring_but_not_allowed(signer: Signer, tmp_path: Path) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org", "other@example.org")
    root = _tree(tmp_path, {"InRelease": signer.clearsign(RELEASE, "other@example.org")})
    result = verify_release(root, "InRelease", keyring, {signer.good})
    assert result.status is Status.SIGNATURE
    assert f"valid signature by {signer.other}, but this key is not allowed" in result.reason
    # Without allowed keys any key in the keyring counts, flagged for a warning.
    anyone = verify_release(root, "InRelease", keyring)
    assert anyone.ok and anyone.any_key


@needs_gpg
def test_expired_key_does_not_count_although_gpgv_exits_zero(
    signer: Signer, tmp_path: Path
) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "old@example.org")
    signed = signer.clearsign(RELEASE, "old@example.org", faked_time="20200101T120000")
    root = _tree(tmp_path, {"InRelease": signed})
    result = verify_release(root, "InRelease", keyring, {signer.old})
    assert result.status is Status.SIGNATURE
    assert "expired key" in result.reason


@needs_gpg
def test_two_signatures_one_allowed_is_enough(signer: Signer, tmp_path: Path) -> None:
    keyring = signer.export(tmp_path / "keys.gpg", "good@example.org", "other@example.org")
    signed = signer.clearsign(RELEASE, "good@example.org", "other@example.org")
    root = _tree(tmp_path, {"InRelease": signed})
    result = verify_release(root, "InRelease", keyring, {signer.other})
    assert result.ok
    assert result.fingerprints == (signer.other,)
    assert set(result.seen) == {signer.good, signer.other}


def test_parse_status_mixed_signatures() -> None:
    """Debian-style: one signature by an expired key, one good (status lines from gpgv)."""
    status = "\n".join(
        [
            "[GNUPG:] NEWSIG",
            "[GNUPG:] KEYEXPIRED 1577923200",
            "[GNUPG:] EXPKEYSIG C8FBBC76590FF393 Old <o@x>",
            "[GNUPG:] VALIDSIG 08945F6D 2020-01-01 1 0 4 0 22 10 01 08945F6DEA228AC1",
            "[GNUPG:] NEWSIG",
            "[GNUPG:] GOODSIG 98A83F636A57D803 Good <g@x>",
            "[GNUPG:] VALIDSIG aaaa 2026-12-06 1 0 4 0 22 10 01 2dbced66672ff8d8",
            "[GNUPG:] NEWSIG",
            "[GNUPG:] ERRSIG C8FB 22 10 01 1577880000 9 08945F6DEA228AC11954",
            "[GNUPG:] NO_PUBKEY C8FB",
        ]
    )
    expired, good, missing = parse_status(status)
    assert expired == Signature("EXPKEYSIG", "C8FBBC76590FF393", "08945F6DEA228AC1")
    assert not expired.valid and "expired key" in expired.reason()
    assert good.valid and good.fingerprint == "2DBCED66672FF8D8"
    assert missing.verdict == "ERRSIG" and missing.no_pubkey
    assert missing.fingerprint == "08945F6DEA228AC11954"
    assert missing.reason() == "key not in the keyring"


def test_parse_status_without_newsig_and_noise() -> None:
    status = "gpgv: noise\n[GNUPG:] PLAINTEXT 74 0\n[GNUPG:] BADSIG ABCD Someone\n"
    assert parse_status(status) == [Signature("BADSIG", "ABCD")]
    assert parse_status("") == []


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("Sat, 05 Dec 2026 10:00:00 UTC", datetime(2026, 12, 5, 10, tzinfo=UTC)),
        ("Sat, 05 Dec 2026 11:00:00 +0100", datetime(2026, 12, 5, 10, tzinfo=UTC)),
        ("Sat, 5 Dec 2026 10:00:00 GMT", datetime(2026, 12, 5, 10, tzinfo=UTC)),
        ("not a date", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_release_date(value: str | None, expected: datetime | None) -> None:
    assert upstreamsig.parse_release_date(value) == expected


def test_symlink_and_oversized_release_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _tree(tmp_path, {"real/Release": RELEASE.encode()})
    (root / "Release").symlink_to("real/Release")
    result = verify_release(root, "Release", tmp_path / "none.gpg")
    assert result.status is Status.SIGNATURE and "not a regular file" in result.reason
    monkeypatch.setattr(upstreamsig, "MAX_RELEASE_BYTES", 10)
    result = verify_release(root, "real/Release", tmp_path / "none.gpg")
    assert result.status is Status.SIGNATURE and "larger than" in result.reason


def test_missing_gpgv_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _tree(tmp_path, {"InRelease": b"-----BEGIN PGP SIGNED MESSAGE-----\n"})
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    with pytest.raises(upstreamsig.GpgvMissingError):
        verify_release(root, "InRelease", tmp_path / "none.gpg")
