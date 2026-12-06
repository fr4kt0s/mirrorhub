"""Verify the upstream signature of APT Release files with gpgv (sender only).

APT signs one file per suite: ``InRelease`` (clear-signed) or ``Release`` with a
detached ``Release.gpg``. It lists the digests of the ``Packages``/``Sources`` files,
which list the digests of every package, so a valid signature over it covers the whole
suite (mirrorhub.indexcheck compares the rest of the chain).

    result = verify_release(root, "dists/noble/InRelease", keyring, allowed={"F6EC…"})
    if result.ok:
        text = result.text          # only the signed text; parse nothing else

gpgv's exit code is not enough: an expired or revoked key still ends with exit code 0
and a ``VALIDSIG`` line. Every signature is judged from its status lines
(``--status-fd``): it counts only with ``GOODSIG`` and ``VALIDSIG`` and a primary key
fingerprint in ``allowed``. One counting signature is enough (Debian signs with two
keys), like APT. The bytes gpgv checks are the bytes hashed here, and the verified text
is gpgv's ``--output``: text outside the signed part (CVE-2016-1252 class) never
reaches the caller.

Not bundled in the importer (the receiver has no upstream keys); needs ``gpgv``.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

STATUS_PREFIX = "[GNUPG:] "
GPGV_TIMEOUT = 60  # seconds per Release file
MAX_RELEASE_BYTES = 64 * 1024 * 1024  # Ubuntu's largest InRelease files are a few MB
DETACHED_SUFFIX = ".gpg"

# Status keywords that end a signature's verdict (one of them per signature).
_VERDICTS = frozenset({"GOODSIG", "EXPSIG", "EXPKEYSIG", "REVKEYSIG", "BADSIG", "ERRSIG"})
_REASONS = {
    "EXPSIG": "signature expired",
    "EXPKEYSIG": "signed with an expired key",
    "REVKEYSIG": "signed with a revoked key",
    "BADSIG": "bad signature (content changed after signing)",
    "ERRSIG": "signature could not be checked",
    "NO_PUBKEY": "key not in the keyring",
}


class GpgvMissingError(RuntimeError):
    """gpgv is not installed."""


class Status(StrEnum):
    """Outcome of verifying one Release file."""

    OK = "ok"  # at least one valid signature by an allowed key
    UNSIGNED = "unsigned"  # Release without Release.gpg
    # cannot be checked here: key not in the keyring, or an expired key/signature (a
    # setup matter: import the current key); nothing suggests tampering
    UNVERIFIED = "unverified"
    SIGNATURE = "signature"  # bad signature, revoked key, key not allowed (see reason)


@dataclass(frozen=True)
class Signature:
    """One signature as gpgv reported it."""

    verdict: str  # GOODSIG, EXPKEYSIG, …, or "" if gpgv gave none
    key_id: str = ""  # long key id from the verdict line
    fingerprint: str = ""  # primary key fingerprint from VALIDSIG/ERRSIG, upper case
    no_pubkey: bool = False

    @property
    def setup_problem(self) -> bool:
        """True if the signature only cannot be checked here (missing or expired key)."""
        return self.no_pubkey or self.verdict in ("EXPSIG", "EXPKEYSIG")

    @property
    def valid(self) -> bool:
        """True for a good signature by a usable key (allowed keys are checked apart)."""
        return self.verdict == "GOODSIG" and bool(self.fingerprint)

    def reason(self) -> str:
        """Return why the signature does not count (empty if it is valid)."""
        if self.valid:
            return ""
        if self.no_pubkey:
            return _REASONS["NO_PUBKEY"]
        return _REASONS.get(self.verdict, "no verdict from gpgv")


def parse_status(text: str) -> list[Signature]:
    """Split gpgv status output into one Signature per signature (``NEWSIG`` starts one)."""
    signatures: list[Signature] = []
    current: dict[str, Any] | None = None

    def close() -> None:
        if current is not None:
            signatures.append(Signature(**current))

    for line in text.splitlines():
        if not line.startswith(STATUS_PREFIX):
            continue
        keyword, _, rest = line[len(STATUS_PREFIX) :].partition(" ")
        fields = rest.split()
        if keyword == "NEWSIG":
            close()
            current = {"verdict": ""}
            continue
        if current is None:  # gpgv versions without NEWSIG: one signature
            if keyword not in _VERDICTS and keyword not in {"VALIDSIG", "NO_PUBKEY"}:
                continue
            current = {"verdict": ""}
        if keyword in _VERDICTS and not current["verdict"]:
            current["verdict"] = keyword
            current["key_id"] = fields[0].upper() if fields else ""
            if keyword == "ERRSIG" and len(fields) >= 7:
                current["fingerprint"] = fields[6].upper()
        elif keyword == "VALIDSIG" and fields:
            # VALIDSIG <fpr> … <sig-class> [<primary-key-fpr>]: the primary key counts.
            current["fingerprint"] = (fields[9] if len(fields) >= 10 else fields[0]).upper()
        elif keyword == "NO_PUBKEY":
            current["no_pubkey"] = True
    close()
    return signatures


def normalize_fingerprint(value: str) -> str:
    """Return a fingerprint in upper case without spaces (as gpgv prints it)."""
    return "".join(value.split()).upper()


@dataclass(frozen=True)
class ReleaseResult:
    """Result of verifying one Release file."""

    path: str  # InRelease or Release, relative to the repository root
    status: Status
    sha256: str  # digest of the signed file exactly as gpgv checked it ("" if unread)
    reason: str = ""
    fingerprints: tuple[str, ...] = ()  # primary keys of the counting signatures
    seen: tuple[str, ...] = ()  # every fingerprint/key id gpgv reported
    text: str | None = None  # verified text (status ok) or the unsigned Release text
    date: datetime | None = None  # Date field, UTC
    valid_until: datetime | None = None  # Valid-Until field, UTC
    any_key: bool = False  # no allowed keys given: any key in the keyring counted
    signatures: tuple[Signature, ...] = field(default=(), repr=False)

    @property
    def ok(self) -> bool:
        """True if the file carries a valid signature by an allowed key."""
        return self.status is Status.OK

    def summary(self) -> dict[str, Any]:
        """Return a JSON-friendly record for manifests and job logs."""
        return {
            "status": self.status.value,
            "reason": self.reason,
            "fingerprints": list(self.fingerprints),
            "seen": list(self.seen),
            "sha256": self.sha256,
            "date": _iso(self.date),
            "valid_until": _iso(self.valid_until),
            "any_key": self.any_key,
        }


def _iso(value: datetime | None) -> str | None:
    return value.strftime("%Y-%m-%dT%H:%M:%SZ") if value is not None else None


def parse_release_date(value: str | None) -> datetime | None:
    """Parse an RFC 2822 date of a Release file as UTC; None if absent or unparsable."""
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value.strip())
    except (TypeError, ValueError, IndexError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def release_dates(text: str) -> tuple[datetime | None, datetime | None]:
    """Return ``Date`` and ``Valid-Until`` from the first stanza of a Release text."""
    values: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            break
        if line[:1] in (" ", "\t") or ":" not in line:
            continue
        name, _, value = line.partition(":")
        values.setdefault(name.strip().lower(), value.strip())
    return parse_release_date(values.get("date")), parse_release_date(values.get("valid-until"))


def _read_regular(path: Path) -> bytes:
    """Read a regular file (not a symlink), refusing anything above MAX_RELEASE_BYTES."""
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise OSError(f"not a regular file: {path.name}")
    if info.st_size > MAX_RELEASE_BYTES:
        raise OSError(f"{path.name} is larger than {MAX_RELEASE_BYTES} bytes")
    with path.open("rb") as handle:
        data = handle.read(MAX_RELEASE_BYTES + 1)
    if len(data) > MAX_RELEASE_BYTES:
        raise OSError(f"{path.name} is larger than {MAX_RELEASE_BYTES} bytes")
    return data


def _gpgv() -> str:
    executable = shutil.which("gpgv")
    if executable is None:
        raise GpgvMissingError("gpgv is not installed in this image")
    return executable


def _run_gpgv(
    keyring: Path, signed: bytes, detached: bytes | None, timeout: int
) -> tuple[str, bytes | None]:
    """Run gpgv on copies of the bytes; return (status text, verified output or None).

    GNUPGHOME is an empty temporary directory so that only ``keyring`` is used (gpgv
    otherwise also reads ``trustedkeys.kbx`` of the home).
    """
    executable = _gpgv()
    with tempfile.TemporaryDirectory(prefix="mirrorhub-gpgv-") as tmp:
        work = Path(tmp)
        home = work / "home"
        home.mkdir(mode=0o700)
        data = work / "data"
        data.write_bytes(signed)
        args = [executable, "--status-fd", "1", "--keyring", str(keyring.resolve())]
        output: Path | None = None
        if detached is None:
            output = work / "verified"
            args += ["--output", str(output), str(data)]
        else:
            signature = work / "data.sig"
            signature.write_bytes(detached)
            args += [str(signature), str(data)]
        env = {
            "GNUPGHOME": str(home),
            "HOME": str(home),
            "LC_ALL": "C",
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        }
        completed = subprocess.run(  # noqa: S603 - fixed argv, no shell
            args,
            capture_output=True,
            env=env,
            timeout=timeout,
            check=False,
        )
        status = completed.stdout.decode("utf-8", errors="replace")
        verified = output.read_bytes() if output is not None and output.exists() else None
        return status, verified


def verify_release(
    root: Path,
    release: str,
    keyring: Path,
    allowed: Collection[str] | None = None,
    *,
    timeout: int = GPGV_TIMEOUT,
) -> ReleaseResult:
    """Verify one ``InRelease`` or ``Release`` (with ``Release.gpg``) below root.

    ``allowed``: primary key fingerprints that may sign this repository; None or empty
    accepts any key in ``keyring`` (``any_key`` is set so callers can warn).
    Raises GpgvMissingError if gpgv is not installed; read errors give status
    ``signature`` with the reason.
    """
    allowed_set = {normalize_fingerprint(value) for value in allowed or ()}
    any_key = not allowed_set
    path = root / release
    try:
        signed = _read_regular(path)
    except OSError as exc:
        return ReleaseResult(release, Status.SIGNATURE, "", f"cannot read: {exc}", any_key=any_key)
    digest = hashlib.sha256(signed).hexdigest()

    clear_signed = posixpath_name(release) == "InRelease"
    detached: bytes | None = None
    if not clear_signed:
        signature_path = path.with_name(path.name + DETACHED_SUFFIX)
        try:
            detached = _read_regular(signature_path)
        except FileNotFoundError:
            text = signed.decode("utf-8", errors="replace")
            date, valid_until = release_dates(text)
            return ReleaseResult(
                release,
                Status.UNSIGNED,
                digest,
                f"no {signature_path.name} next to {path.name}",
                text=text,
                date=date,
                valid_until=valid_until,
                any_key=any_key,
            )
        except OSError as exc:
            return ReleaseResult(
                release, Status.SIGNATURE, digest, f"cannot read: {exc}", any_key=any_key
            )

    try:
        status_text, verified = _run_gpgv(keyring, signed, detached, timeout)
    except subprocess.TimeoutExpired:
        return ReleaseResult(
            release, Status.SIGNATURE, digest, f"gpgv timed out after {timeout} s", any_key=any_key
        )
    signatures = parse_status(status_text)
    seen = tuple(
        sig.fingerprint or sig.key_id for sig in signatures if sig.fingerprint or sig.key_id
    )
    counting = tuple(
        sig.fingerprint
        for sig in signatures
        if sig.valid and (any_key or sig.fingerprint in allowed_set)
    )
    if not counting:
        unverified = bool(signatures) and all(sig.setup_problem for sig in signatures)
        return ReleaseResult(
            release,
            Status.UNVERIFIED if unverified else Status.SIGNATURE,
            digest,
            _failure_reason(signatures, allowed_set),
            seen=seen,
            any_key=any_key,
            signatures=tuple(signatures),
        )
    if clear_signed:
        if verified is None:
            return ReleaseResult(
                release,
                Status.SIGNATURE,
                digest,
                "gpgv wrote no verified text",
                seen=seen,
                any_key=any_key,
                signatures=tuple(signatures),
            )
        text = verified.decode("utf-8", errors="replace")
    else:
        text = signed.decode("utf-8", errors="replace")
    date, valid_until = release_dates(text)
    return ReleaseResult(
        release,
        Status.OK,
        digest,
        "",
        fingerprints=tuple(dict.fromkeys(counting)),
        seen=seen,
        text=text,
        date=date,
        valid_until=valid_until,
        any_key=any_key,
        signatures=tuple(signatures),
    )


def posixpath_name(path: str) -> str:
    """Return the last component of a slash-separated path."""
    return path.rsplit("/", 1)[-1]


def _failure_reason(signatures: list[Signature], allowed: set[str]) -> str:
    """Describe why no signature counted, naming the fingerprints involved."""
    if not signatures:
        return "no signature found"
    parts: list[str] = []
    for sig in signatures:
        who = sig.fingerprint or sig.key_id or "unknown key"
        if sig.valid:
            parts.append(f"valid signature by {who}, but this key is not allowed")
        else:
            parts.append(f"{sig.reason()} ({who})")
    if allowed and not any(sig.valid for sig in signatures):
        parts.append("allowed: " + ", ".join(sorted(allowed)))
    return "; ".join(parts)
