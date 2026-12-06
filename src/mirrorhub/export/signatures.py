"""Upstream signature and freshness check of a mirrored tree (sender).

Runs before the index check, after a sync and in the export job: every APT Release
file of the inventory (``indexcheck.apt.release_files``) is verified with
mirrorhub.upstreamsig. The signed texts go to ``indexcheck.collect(verified=…)`` so the
hash chain Release → Packages → pool starts at a signature.

Findings (``indexcheck.Finding``) are of two classes:

- integrity (``signature``, ``rollback``, ``changed``, and the index check's ``sha256``
  and ``size``): a bad signature, a revoked or not allowed key, an old state served
  again, a Release replaced after the check, or a file that differs from what its
  index names. They block in every mode (the signature kinds unless the signature
  check is off), "Export anyway" does not clear them, and the sync worker quarantines
  the files (mirrorhub.export.quarantine).
- setup (``unverified``: key not in the keyring or expired; ``unsigned``, ``expired``,
  ``stale``, ``unlisted``): block only in mode block, so keys can be imported and
  upstreams looked at while the check runs in warn.

The mode ``off`` skips gpgv; the index check then reads Release files as before.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mirrorhub.enums import SignatureCheck
from mirrorhub.indexcheck import apt
from mirrorhub.indexcheck.common import Finding, Inventory
from mirrorhub.upstreamsig import ReleaseResult, Status, verify_release

SETUP_KINDS = frozenset({"unverified", "unsigned", "expired", "stale", "unlisted"})
INTEGRITY_KINDS = frozenset({"signature", "rollback", "changed", "sha256", "size"})
SIGNATURE_KINDS = SETUP_KINDS | frozenset({"signature", "rollback", "changed"})
# Start of the job summary when an integrity finding blocked (no "Export anyway").
INTEGRITY_PREFIX = "integrity check failed"
# A Release dated further ahead than this is reported (clock skew on either side).
FUTURE_TOLERANCE = timedelta(days=1)


@dataclass
class Outcome:
    """Result of the signature check of one tree."""

    mode: str
    keyring: str
    results: dict[str, ReleaseResult] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    any_key: bool = False

    def verified(self) -> dict[str, str | None]:
        """Release path → signed text for indexcheck; None where the signature failed.

        Unsigned Release files are left out: the index check reads them as before.
        """
        texts: dict[str, str | None] = {}
        for path, result in self.results.items():
            if result.status is Status.OK:
                texts[path] = result.text
            elif result.status in (Status.SIGNATURE, Status.UNVERIFIED):
                texts[path] = None
        return texts

    def digests(self) -> dict[str, str]:
        """SHA-256 of each verified Release file as gpgv checked it."""
        return {
            path: result.sha256
            for path, result in self.results.items()
            if result.status is Status.OK and result.sha256
        }

    def newest_date(self) -> datetime | None:
        """Newest Date among the verified Release files (for the receiver's age display)."""
        dates = [r.date for r in self.results.values() if r.status is Status.OK and r.date]
        return max(dates) if dates else None

    def summary(self) -> dict[str, Any]:
        """Return the manifest field ``index_check.signatures``."""
        counts: dict[str, int] = {}
        for result in self.results.values():
            counts[result.status.value] = counts.get(result.status.value, 0) + 1
        newest = self.newest_date()
        return {
            "mode": self.mode,
            "keyring": self.keyring,
            "any_key": self.any_key,
            "releases": {path: result.summary() for path, result in sorted(self.results.items())},
            "counts": dict(sorted(counts.items())),
            "newest_date": newest.strftime("%Y-%m-%dT%H:%M:%SZ") if newest else None,
        }


def check(
    mode: str,
    inventory: Inventory,
    root: Path,
    keyring: Path,
    *,
    allowed: Collection[str] | None = None,
    max_age_days: int = 0,
    now: datetime | None = None,
    progress: Any = None,
) -> Outcome | None:
    """Verify every APT Release file of the inventory; None if off or there are none.

    ``allowed``: primary fingerprints that may sign this repository (empty or None: any
    key in the keyring; ``Outcome.any_key`` lets callers warn).
    """
    if mode == SignatureCheck.OFF:
        return None
    now = now or datetime.now(UTC)
    outcome = Outcome(mode=mode, keyring=keyring.name, any_key=not allowed)
    releases = apt.release_files(inventory)
    if not releases:
        return None  # no APT Release files: nothing to verify
    if not keyring.is_file():
        for release in releases:
            reason = f"keyring {keyring.name} does not exist: import the repository's key"
            outcome.findings.append(Finding("unverified", release, release, reason))
            outcome.results[release] = ReleaseResult(release, Status.UNVERIFIED, "", reason)
        return outcome
    for release in releases:
        if progress is not None:
            progress(release)
        result = verify_release(root, release, keyring, allowed)
        outcome.results[release] = result
        if result.status is Status.SIGNATURE:
            outcome.findings.append(Finding("signature", release, release, result.reason))
        elif result.status is Status.UNVERIFIED:
            outcome.findings.append(Finding("unverified", release, release, result.reason))
        elif result.status is Status.UNSIGNED:
            outcome.findings.append(Finding("unsigned", release, release, result.reason))
        outcome.findings.extend(_freshness(result, max_age_days, now))
    return outcome


def _freshness(result: ReleaseResult, max_age_days: int, now: datetime) -> list[Finding]:
    """Valid-Until in the past, Date too old or in the future."""
    if result.status in (Status.SIGNATURE, Status.UNVERIFIED):
        return []  # dates of an unverified text mean nothing
    findings: list[Finding] = []
    path = result.path
    if result.valid_until is not None and result.valid_until < now:
        findings.append(
            Finding("expired", path, path, f"Valid-Until {_fmt(result.valid_until)} has passed")
        )
    if result.date is not None:
        if result.date > now + FUTURE_TOLERANCE:
            findings.append(Finding("stale", path, path, f"Date {_fmt(result.date)} lies ahead"))
        elif max_age_days > 0 and result.date < now - timedelta(days=max_age_days):
            findings.append(
                Finding(
                    "stale",
                    path,
                    path,
                    f"Date {_fmt(result.date)} is older than {max_age_days} day(s)",
                )
            )
    return findings


def _fmt(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M UTC")


def changed_after_verification(outcome: Outcome | None, inventory: Inventory) -> list[Finding]:
    """Return findings for Release files whose packed digest differs from the verified bytes.

    The export fills every digest while packing; a difference means the file was
    replaced between the signature check and packing.
    """
    if outcome is None:
        return []
    findings: list[Finding] = []
    for path, digest in outcome.digests().items():
        entry = inventory.get(path)
        found = entry.get("sha256") if entry else None
        if found and found != digest:
            findings.append(
                Finding("changed", path, path, "differs from the file whose signature was checked")
            )
    return findings


def blocking(
    findings: Iterable[Finding], index_mode: str, signature_mode: str
) -> tuple[bool, bool]:
    """Return (blocks, integrity) for a combined index and signature report.

    Integrity findings (also wrong sizes and digests) always block; setup findings
    block in signature mode block; the index check's other findings (missing,
    unparsable, unsafe) block in index mode block.
    """
    integrity = setup = index = False
    for finding in findings:
        if finding.kind in INTEGRITY_KINDS:
            integrity = True
        elif finding.kind in SETUP_KINDS:
            setup = True
        else:
            index = True
    blocks = (
        integrity
        or (setup and signature_mode == SignatureCheck.BLOCK)
        or (index and index_mode == "block")
    )
    return blocks, integrity


# --- rollback state -------------------------------------------------------------


def state_path(state_dir: Path, slug: str) -> Path:
    """Per-repository file with the newest accepted Date of every Release path."""
    return state_dir / "signatures" / f"{slug}.json"


def load_state(path: Path) -> dict[str, str]:
    """Return Release path → newest accepted Date (ISO, UTC); empty if absent or broken."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    dates = data.get("dates") if isinstance(data, dict) else None
    if not isinstance(dates, dict):
        return {}
    return {str(k): str(v) for k, v in dates.items() if isinstance(v, str)}


def rollbacks(outcome: Outcome | None, state: dict[str, str]) -> list[Finding]:
    """Return findings for verified Release files dated before the accepted Date of their path."""
    if outcome is None:
        return []
    findings: list[Finding] = []
    for path, result in outcome.results.items():
        if result.status is not Status.OK or result.date is None or path not in state:
            continue
        try:
            accepted = datetime.fromisoformat(state[path])
        except ValueError:
            continue
        if accepted.tzinfo is None:
            accepted = accepted.replace(tzinfo=UTC)
        if result.date < accepted:
            findings.append(
                Finding(
                    "rollback",
                    path,
                    path,
                    f"Date {_fmt(result.date)} is older than the accepted {_fmt(accepted)}",
                )
            )
    return findings


def save_state(path: Path, outcome: Outcome | None, state: dict[str, str]) -> None:
    """Record the newest verified Date per Release path.

    Called only after a run nothing blocked. Written atomically. To accept an older
    upstream state (a mirror switch), the operator resets the file (web UI,
    reset_state).
    """
    if outcome is None:
        return
    dates = dict(state)
    for release, result in outcome.results.items():
        if result.status is not Status.OK or result.date is None:
            continue
        value = result.date.astimezone(UTC).isoformat()
        if release not in dates or dates[release] < value:
            dates[release] = value
    if dates == state:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump({"version": 1, "dates": dict(sorted(dates.items()))}, stream, indent=1)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def reset_state(path: Path) -> bool:
    """Forget the accepted Dates of a repository; return True if there were any."""
    try:
        path.unlink()
    except FileNotFoundError:
        return False
    return True
