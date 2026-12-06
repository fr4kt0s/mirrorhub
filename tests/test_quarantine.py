"""Quarantine incidents (mirrorhub.export.quarantine): move, report, limits, retention."""

from __future__ import annotations

import hashlib
import json
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from mirrorhub.export import quarantine
from mirrorhub.export.manifest import snapshot
from mirrorhub.indexcheck.common import Finding

NOW = datetime(2026, 12, 6, 12, tzinfo=UTC)
BIG = 10**9


def _tree(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        target = root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return root


def _isolate(
    tmp_path: Path,
    root: Path,
    findings: list[Finding],
    *,
    attempt: int = 1,
    incident_max: int = BIG,
    total_max: int = BIG,
) -> quarantine.Incident | None:
    files = quarantine.candidates(findings, snapshot(root))
    return quarantine.isolate(
        tmp_path / "quarantine",
        "noble",
        7,
        attempt,
        root,
        files,
        context={"upstream": "archive.example.org/ubuntu", "tool": "rsync"},
        max_incident_bytes=incident_max,
        max_total_bytes=total_max,
        now=NOW,
    )


def test_tampered_file_is_moved_with_a_report(tmp_path: Path) -> None:
    root = _tree(tmp_path / "data", {"pool/a.deb": b"evil!", "pool/b.deb": b"good"})
    finding = Finding("sha256", "pool/a.deb", "dists/noble/main/binary-amd64/Packages")
    incident = _isolate(tmp_path, root, [finding, Finding("missing", "pool/c.deb", "P")])
    assert incident is not None
    assert incident.incident_id == "20261206T120000Z-job7"
    assert not (root / "pool/a.deb").exists()  # out of the mirror
    assert (root / "pool/b.deb").exists()
    assert incident.repeated == []
    assert "1 file(s) quarantined" in incident.summary()

    directory = tmp_path / "quarantine" / "noble" / incident.incident_id
    assert {p.name for p in directory.iterdir()} == {
        "files.tar",
        "report.json",
        "report.json.sha256",
        "state.json",
        ".done",
    }
    with tarfile.open(directory / "files.tar") as tar:
        member = tar.extractfile("attempt1/pool/a.deb")
        assert member is not None and member.read() == b"evil!"
    report_bytes = (directory / "report.json").read_bytes()
    digest = (directory / "report.json.sha256").read_text().split()[0]
    assert digest == hashlib.sha256(report_bytes).hexdigest()
    report = json.loads(report_bytes)
    assert report["upstream"] == "archive.example.org/ubuntu"
    assert report["files"] == [
        {
            "path": "pool/a.deb",
            "attempt": 1,
            "kind": "sha256",
            "source": "dists/noble/main/binary-amd64/Packages",
            "detail": "",
            "size": 5,
            "sha256": hashlib.sha256(b"evil!").hexdigest(),
            "stored": True,
            "time": "2026-12-06T12:00:00Z",
        }
    ]


def test_second_attempt_appends_and_reports_repeated_paths(tmp_path: Path) -> None:
    root = _tree(tmp_path / "data", {"pool/a.deb": b"evil!"})
    finding = Finding("size", "pool/a.deb", "Packages", "expected 4, found 5")
    first = _isolate(tmp_path, root, [finding])
    assert first is not None
    _tree(root, {"pool/a.deb": b"evil?"})  # the upstream serves it wrong again
    second = _isolate(tmp_path, root, [finding], attempt=2)
    assert second is not None
    assert second.incident_id == first.incident_id
    assert second.repeated == ["pool/a.deb"]
    info = quarantine.load(tmp_path / "quarantine", "noble", first.incident_id)
    assert info is not None
    assert [entry["attempt"] for entry in info.files] == [1, 2]
    with tarfile.open(info.directory / "files.tar") as tar:
        assert sorted(tar.getnames()) == ["attempt1/pool/a.deb", "attempt2/pool/a.deb"]


def test_limits_keep_only_the_report_but_remove_the_file(tmp_path: Path) -> None:
    root = _tree(tmp_path / "data", {"pool/a.deb": b"x" * 100, "pool/b.deb": b"y" * 10})
    findings = [Finding("sha256", "pool/a.deb", "P"), Finding("sha256", "pool/b.deb", "P")]
    incident = _isolate(tmp_path, root, findings, incident_max=50)
    assert incident is not None
    stored = {entry["path"]: entry["stored"] for entry in incident.files}
    assert stored == {"pool/a.deb": False, "pool/b.deb": True}
    assert not (root / "pool/a.deb").exists() and not (root / "pool/b.deb").exists()
    assert "quarantine limit reached" in incident.summary()


def test_candidates_follow_symlinks_and_take_release_gpg(tmp_path: Path) -> None:
    root = _tree(
        tmp_path / "data",
        {"pool/real.deb": b"z", "dists/s/Release": b"r", "dists/s/Release.gpg": b"g"},
    )
    (root / "pool/link.deb").symlink_to("real.deb")
    findings = [
        Finding("sha256", "pool/link.deb", "P"),
        Finding("signature", "dists/s/Release", "dists/s/Release", "bad signature"),
        Finding("unsigned", "dists/x/Release", "dists/x/Release"),  # not quarantined
        Finding("missing", "pool/gone.deb", "P"),
    ]
    assert list(quarantine.candidates(findings, snapshot(root))) == [
        "dists/s/Release",
        "dists/s/Release.gpg",
        "pool/real.deb",
    ]


def test_nothing_to_move(tmp_path: Path) -> None:
    root = _tree(tmp_path / "data", {"pool/a.deb": b"a"})
    assert _isolate(tmp_path, root, [Finding("missing", "pool/b.deb", "P")]) is None
    assert not (tmp_path / "quarantine").exists()


def test_list_mark_investigated_and_purge(tmp_path: Path) -> None:
    root = _tree(tmp_path / "data", {"pool/a.deb": b"evil!"})
    incident = _isolate(tmp_path, root, [Finding("sha256", "pool/a.deb", "P")])
    assert incident is not None
    base = tmp_path / "quarantine"
    [info] = quarantine.list_incidents(base)
    assert info.open and info.job_id == 7 and info.archive_bytes > 0
    assert quarantine.stored_total(base) == info.archive_bytes

    assert quarantine.purge(base, 90, NOW + timedelta(days=365)) == []  # open: never
    quarantine.mark_investigated(info, actor="admin", note="mirror was stale", now=NOW)
    [info] = quarantine.list_incidents(base)
    assert not info.open and info.state["note"] == "mirror was stale"
    assert quarantine.purge(base, 90, NOW + timedelta(days=89)) == []
    assert quarantine.purge(base, 90, NOW + timedelta(days=91)) == [f"noble/{incident.incident_id}"]
    assert quarantine.list_incidents(base) == []


@pytest.mark.parametrize(("slug", "incident"), [("..", "x"), ("noble", "../x"), ("", "x")])
def test_load_refuses_names_that_leave_the_directory(
    tmp_path: Path, slug: str, incident: str
) -> None:
    assert quarantine.load(tmp_path, slug, incident) is None
