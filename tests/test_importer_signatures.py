"""Receiver side of the upstream signature check: shown, never verified (no upstream keys)."""

from __future__ import annotations

import json
from pathlib import Path

from mirrorhub.importer import cli, webdata
from mirrorhub.importer.checks import SLUG_RE

SIGNATURES = {
    "mode": "block",
    "counts": {"ok": 3},
    "newest_date": "2026-12-05T10:00:00Z",
    "releases": {},
}


def test_upstream_signatures_summary() -> None:
    manifest = {"index_check": {"mode": "block", "signatures": SIGNATURES}}
    assert webdata.upstream_signatures(manifest) == (
        "3 ok; newest Release 2026-12-05T10:00:00Z (mode block)"
    )
    mixed = {"mode": "warn", "counts": {"ok": 1, "unverified": 2}}
    assert webdata.upstream_signatures({"index_check": {"signatures": mixed}}) == (
        "1 ok, 2 unverified (mode warn)"
    )
    assert webdata.upstream_signatures({"index_check": {"mode": "off"}}) == ""
    assert webdata.upstream_signatures({}) == ""


def test_release_date_for_the_import_event(tmp_path: Path) -> None:
    (tmp_path / "manifest.json").write_text(
        json.dumps({"index_check": {"signatures": SIGNATURES}}), encoding="utf-8"
    )
    assert cli._release_date_of(tmp_path) == "2026-12-05T10:00:00Z"
    (tmp_path / "manifest.json").write_text(json.dumps({"index_check": {}}), encoding="utf-8")
    assert cli._release_date_of(tmp_path) is None
    assert cli._release_date_of(tmp_path / "missing") is None


def test_quarantine_in_the_inbox_is_listed_never_imported(tmp_path: Path) -> None:
    """An uploader with quarantine = "files" delivers incidents into the inbox."""
    incident = tmp_path / "_quarantine" / "ubuntu" / "20261206T120000Z-job7"
    incident.mkdir(parents=True)
    (incident / "files.tar").write_bytes(b"x")
    assert cli.quarantine_incidents(tmp_path) == []  # not complete without .done
    (incident / ".done").write_text("")
    assert cli.quarantine_incidents(tmp_path) == ["ubuntu/20261206T120000Z-job7"]
    assert not SLUG_RE.fullmatch("_quarantine")  # never taken for a repository
