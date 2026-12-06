"""Upstream signature check of a tree (mirrorhub.export.signatures) with the index check."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from gpg_helpers import HAVE_GPG, Signer, make_signer, packages, release, signed_apt_tree
from mirrorhub import indexcheck
from mirrorhub.export import signatures
from mirrorhub.export.manifest import snapshot
from mirrorhub.indexcheck.common import Finding

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)

pytestmark = pytest.mark.skipif(not HAVE_GPG, reason="needs gpg and gpgv")


@pytest.fixture(scope="module")
def signer(tmp_path_factory: pytest.TempPathFactory) -> Signer:
    return make_signer(tmp_path_factory.mktemp("gpg") / "home")


@pytest.fixture
def keyring(signer: Signer, tmp_path: Path) -> Path:
    return signer.export(tmp_path / "gnupg" / "trustedkeys.gpg", "good@example.org")


def _run(
    root: Path, keyring: Path, mode: str = "block", max_age_days: int = 0
) -> tuple[signatures.Outcome, indexcheck.Report]:
    inventory = snapshot(root)
    outcome = signatures.check(mode, inventory, root, keyring, now=NOW, max_age_days=max_age_days)
    assert outcome is not None
    plan = indexcheck.collect(inventory, root, verified=outcome.verified())
    plan.findings.extend(outcome.findings)
    return outcome, indexcheck.evaluate(plan, inventory)


def _kinds(report: indexcheck.Report) -> list[str]:
    return [finding.kind for finding in report.findings]


def test_signed_tree_is_clean(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    outcome, report = _run(root, keyring)
    assert report.ok, report.lines()
    assert report.references == 2  # Packages (from InRelease) and the .deb
    summary = outcome.summary()
    assert summary["counts"] == {"ok": 1}
    assert summary["releases"]["dists/noble/InRelease"]["fingerprints"] == [signer.good]
    assert summary["newest_date"] == "2026-12-05T10:00:00Z"
    assert summary["any_key"] is True


def test_tampered_packages_is_found_through_the_signed_release(
    signer: Signer, keyring: Path, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    pool = signed_apt_tree(root, signer)
    forged = {"pool/main/t/tool_1_all.deb": b"x" * len(next(iter(pool.values())))}
    (root / "dists/noble/main/binary-amd64/Packages").write_bytes(packages(forged))
    _outcome, report = _run(root, keyring)
    assert "sha256" in _kinds(report) or "size" in _kinds(report)


def test_text_outside_the_signature_is_ignored(
    signer: Signer, keyring: Path, tmp_path: Path
) -> None:
    """A second SHA256 section appended after the signature must not be read."""
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    path = root / "dists/noble/InRelease"
    evil = b"\nSHA256:\n " + hashlib.sha256(b"evil").hexdigest().encode() + b" 4 main/evil\n"
    path.write_bytes(path.read_bytes() + evil)
    _outcome, report = _run(root, keyring)
    assert report.ok
    assert not any("evil" in line for line in report.lines())


def test_unknown_key_is_unverified_and_a_setup_finding(signer: Signer, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer, user="other@example.org")
    keyring = signer.export(tmp_path / "k.gpg", "good@example.org")
    _outcome, report = _run(root, keyring, mode="warn")
    assert "unverified" in _kinds(report)
    assert signatures.blocking(report.findings, "block", "warn") == (False, False)
    assert signatures.blocking(report.findings, "block", "block") == (True, False)


def test_missing_keyring_is_unverified(signer: Signer, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    outcome, report = _run(root, tmp_path / "missing.gpg", mode="warn")
    assert _kinds(report) == ["unverified"]
    assert "does not exist" in report.findings[0].detail
    assert outcome.verified() == {"dists/noble/InRelease": None}


def test_bad_signature_is_an_integrity_finding(
    signer: Signer, keyring: Path, tmp_path: Path
) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    path = root / "dists/noble/InRelease"
    path.write_bytes(path.read_bytes().replace(b"Suite: noble", b"Suite: evil!"))
    _outcome, report = _run(root, keyring, mode="warn")
    assert "signature" in _kinds(report)
    assert signatures.blocking(report.findings, "warn", "warn") == (True, True)


def test_unsigned_release_and_unlisted_index(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    # An index file below the signed suite that its InRelease does not list.
    extra = packages({"pool/main/t/tool_1_all.deb": b"debian package" * 64})
    (root / "dists/noble/main/binary-i386").mkdir(parents=True)
    (root / "dists/noble/main/binary-i386/Packages").write_bytes(extra)
    # A second suite with an unsigned Release.
    (root / "dists/other").mkdir()
    (root / "dists/other/Release").write_text(release({}), encoding="utf-8")
    _outcome, report = _run(root, keyring, mode="warn")
    by_kind = {finding.kind: finding for finding in report.findings}
    assert set(by_kind) == {"unlisted", "unsigned"}
    assert by_kind["unlisted"].path == "dists/noble/main/binary-i386/Packages"
    assert by_kind["unlisted"].source == "dists/noble/InRelease"
    assert by_kind["unsigned"].path == "dists/other/Release"


def test_freshness(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(
        root,
        signer,
        date="Mon, 01 Jun 2026 00:00:00 UTC",
        valid_until="Mon, 08 Jun 2026 00:00:00 UTC",
    )
    _outcome, report = _run(root, keyring, max_age_days=7)
    details = {finding.kind: finding.detail for finding in report.findings}
    assert set(details) == {"expired", "stale"}
    assert "older than 7 day(s)" in details["stale"]
    # Without an age limit only Valid-Until counts.
    _outcome, report = _run(root, keyring)
    assert _kinds(report) == ["expired"]


def test_date_in_the_future(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer, date="Wed, 09 Dec 2026 00:00:00 UTC")
    _outcome, report = _run(root, keyring)
    assert _kinds(report) == ["stale"]
    assert "lies ahead" in report.findings[0].detail


def test_rollback_state(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    state_file = signatures.state_path(tmp_path / "state", "noble")
    root = tmp_path / "repo"
    signed_apt_tree(root, signer, date="Sat, 05 Dec 2026 10:00:00 UTC")
    outcome, _report = _run(root, keyring)
    signatures.save_state(state_file, outcome, signatures.load_state(state_file))
    assert signatures.load_state(state_file) == {
        "dists/noble/InRelease": "2026-12-05T10:00:00+00:00"
    }

    older = tmp_path / "older"
    signed_apt_tree(older, signer, date="Tue, 01 Dec 2026 10:00:00 UTC")
    outcome, _report = _run(older, keyring)
    found = signatures.rollbacks(outcome, signatures.load_state(state_file))
    assert [finding.kind for finding in found] == ["rollback"]
    assert signatures.blocking(found, "off", "warn") == (True, True)
    # An older state never lowers the accepted date.
    signatures.save_state(state_file, outcome, signatures.load_state(state_file))
    assert signatures.load_state(state_file)["dists/noble/InRelease"].startswith("2026-12-05")
    # The operator accepts the older state: the file is reset.
    assert signatures.reset_state(state_file) is True
    assert signatures.rollbacks(outcome, signatures.load_state(state_file)) == []
    assert signatures.reset_state(state_file) is False


def test_release_changed_after_verification(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    inventory = snapshot(root)
    outcome = signatures.check("block", inventory, root, keyring, now=NOW)
    assert signatures.changed_after_verification(outcome, inventory) == []
    inventory["dists/noble/InRelease"]["sha256"] = "0" * 64
    found = signatures.changed_after_verification(outcome, inventory)
    assert [finding.kind for finding in found] == ["changed"]


def test_off_and_trees_without_release(signer: Signer, keyring: Path, tmp_path: Path) -> None:
    root = tmp_path / "repo"
    signed_apt_tree(root, signer)
    assert signatures.check("off", snapshot(root), root, keyring) is None
    flat = tmp_path / "flat"
    (flat / "pool").mkdir(parents=True)
    (flat / "Packages").write_bytes(b"")
    assert signatures.check("block", snapshot(flat), flat, keyring) is None


@pytest.mark.parametrize(
    ("kinds", "index_mode", "signature_mode", "expected"),
    [
        (["missing"], "warn", "block", (False, False)),
        (["missing"], "block", "warn", (True, False)),
        (["unsigned"], "block", "warn", (False, False)),
        (["stale"], "warn", "block", (True, False)),
        (["changed"], "off", "warn", (True, True)),
        (["sha256"], "warn", "warn", (True, True)),
        (["size"], "off", "off", (True, True)),
        ([], "block", "block", (False, False)),
    ],
)
def test_blocking(
    kinds: list[str], index_mode: str, signature_mode: str, expected: tuple[bool, bool]
) -> None:
    findings = [Finding(kind, "p", "s") for kind in kinds]
    assert signatures.blocking(findings, index_mode, signature_mode) == expected
