"""Throw-away OpenPGP keys and signed APT trees for the upstream signature tests."""

from __future__ import annotations

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

HAVE_GPG = shutil.which("gpg") is not None and shutil.which("gpgv") is not None


class Signer:
    """A throw-away GNUPGHOME with signing keys; attributes hold the test fingerprints."""

    def __init__(self, home: Path) -> None:
        self.home = home
        home.mkdir(mode=0o700)
        self.good = ""
        self.other = ""
        self.old = ""

    def gpg(self, *args: str, data: bytes | None = None) -> bytes:
        """Run gpg in this home and return its output."""
        env = {**os.environ, "GNUPGHOME": str(self.home), "LC_ALL": "C"}
        return subprocess.run(
            ["gpg", "--batch", "--quiet", "--passphrase", "", "--pinentry-mode", "loopback", *args],
            input=data,
            capture_output=True,
            env=env,
            check=True,
        ).stdout

    def new_key(self, email: str, *, faked_time: str | None = None, expire: str = "never") -> str:
        """Create an ed25519 signing key; return its fingerprint."""
        extra = ["--faked-system-time", faked_time] if faked_time else []
        self.gpg(*extra, "--quick-gen-key", f"Test <{email}>", "ed25519", "sign", expire)
        listing = self.gpg("--with-colons", "--list-keys", email).decode()
        return next(line.split(":")[9] for line in listing.splitlines() if line.startswith("fpr"))

    def export(self, path: Path, *emails: str) -> Path:
        """Write the public keys to a keyring file."""
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.gpg("--export", *emails))
        return path

    def clearsign(self, text: str, *users: str, faked_time: str | None = None) -> bytes:
        """Return text clear-signed by the given users."""
        extra = ["--faked-system-time", faked_time] if faked_time else []
        signers = [arg for user in users for arg in ("--local-user", user)]
        return self.gpg(*extra, *signers, "--clearsign", data=text.encode())

    def detach_sign(self, data: bytes, user: str) -> bytes:
        """Return an armored detached signature of data."""
        return self.gpg("--local-user", user, "--armor", "--detach-sign", data=data)


def make_signer(home: Path) -> Signer:
    """Create a signer with keys good, other (valid) and old (expired since 2020)."""
    signer = Signer(home)
    signer.good = signer.new_key("good@example.org")
    signer.other = signer.new_key("other@example.org")
    signer.old = signer.new_key("old@example.org", faked_time="20200101T000000", expire="1d")
    return signer


def packages(files: dict[str, bytes]) -> bytes:
    """Return a Packages index naming the given pool files."""
    stanzas = []
    for index, (path, data) in enumerate(sorted(files.items())):
        stanzas.append(
            f"Package: p{index}\nVersion: 1\nFilename: {path}\n"
            f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n"
        )
    return ("\n".join(stanzas) + "\n").encode()


def release(
    index_files: dict[str, bytes],
    *,
    date: str = "Sat, 05 Dec 2026 10:00:00 UTC",
    valid_until: str | None = None,
) -> str:
    """Return a Release text listing the index files (paths relative to its directory)."""
    lines = ["Origin: Test", "Suite: noble", f"Date: {date}"]
    if valid_until:
        lines.append(f"Valid-Until: {valid_until}")
    lines.append("SHA256:")
    for path, data in sorted(index_files.items()):
        lines.append(f" {hashlib.sha256(data).hexdigest()} {len(data)} {path}")
    return "\n".join(lines) + "\n"


def write_tree(root: Path, files: dict[str, bytes]) -> Path:
    """Write files below root; return root."""
    for relative, data in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


def signed_apt_tree(
    root: Path,
    signer: Signer,
    *,
    user: str = "good@example.org",
    date: str = "Sat, 05 Dec 2026 10:00:00 UTC",
    valid_until: str | None = None,
) -> dict[str, bytes]:
    """Write a one-suite APT tree with an InRelease signed by user; return the pool files."""
    pool = {"pool/main/t/tool_1_all.deb": b"debian package" * 64}
    index = packages(pool)
    text = release({"main/binary-amd64/Packages": index}, date=date, valid_until=valid_until)
    write_tree(
        root,
        {
            **pool,
            "dists/noble/main/binary-amd64/Packages": index,
            "dists/noble/InRelease": signer.clearsign(text, user),
        },
    )
    return pool
