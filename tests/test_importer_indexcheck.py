"""Receiver: check --index and exports published despite index check findings."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from mirrorhub.importer.apply import Options, import_export
from mirrorhub.importer.cli import main
from mirrorhub.importer.config import Config
from test_importer import Tree, build_export, fnode, refresh


def _packages(*names: tuple[str, str]) -> str:
    """Packages naming (path, content) pairs with their size and SHA-256."""
    return "".join(
        f"Package: {Path(path).stem}\nFilename: {path}\nSize: {len(data)}\n"
        f"SHA256: {hashlib.sha256(data.encode()).hexdigest()}\n\n"
        for path, data in names
    )


CONSISTENT: Tree = {
    "Packages": fnode(_packages(("pool/a.deb", "aaa"))),
    "pool/a.deb": fnode("aaa"),
}
# The sender published a tree whose index names a file it does not hold.
INCONSISTENT: Tree = {
    "Packages": fnode(_packages(("pool/a.deb", "aaa"), ("pool/x.deb", "xxx"))),
    "pool/a.deb": fnode("aaa"),
}
ID1 = "20261101T000000Z-full"


def _setup(tmp_path: Path, tree: Tree) -> list[str]:
    settings = tmp_path / "importer.toml"
    settings.write_text(
        'export_dir = "in"\nmirror_root = "out"\nstate_dir = "st"\nevents_dir = "ev"\n'
    )
    build_export(tmp_path / "in", "20261101T000000Z", "full", tree)
    base = ["--config", str(settings)]
    assert main([*base, "import", "--slug", "ubuntu"]) == 0
    return base


def _events(tmp_path: Path, kind: str) -> list[dict[str, object]]:
    documents = [json.loads(path.read_text()) for path in sorted((tmp_path / "ev").iterdir())]
    return [document for document in documents if document["event"] == kind]


def test_consistent_repository(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    base = _setup(tmp_path, CONSISTENT)
    capsys.readouterr()
    assert main([*base, "check", "--slug", "ubuntu", "--index"]) == 0
    output = capsys.readouterr().out
    assert "index ok ubuntu: 1 files named by 1 indices (apt)" in output
    event = _events(tmp_path, "index_check")[-1]
    assert event["origin"] == "check"
    assert (event["findings"], event["counts"], event["formats"]) == (0, {}, ["apt"])
    assert "index_findings" not in _events(tmp_path, "tree_check")[-1]


def test_index_findings_exit_12_with_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    base = _setup(tmp_path, INCONSISTENT)
    capsys.readouterr()
    assert main([*base, "check", "--slug", "ubuntu"]) == 0  # the tree matches files.json
    assert _events(tmp_path, "index_check") == []

    reports = tmp_path / "reports"
    command = [*base, "check", "--slug", "ubuntu", "--index", "--output-dir", str(reports)]
    assert main(command) == 12
    output = capsys.readouterr().out
    assert "index ubuntu: 1 problems in 2 files named by 1 indices (apt):" in output
    assert "missing: pool/x.deb (from Packages)" in output
    assert (reports / "ubuntu" / "index.txt").read_text() == (
        "missing: pool/x.deb (from Packages)\n"
    )
    event = _events(tmp_path, "index_check")[-1]
    assert (event["findings"], event["counts"]) == (1, {"missing": 1})


def test_a_differing_tree_takes_precedence(tmp_path: Path) -> None:
    base = _setup(tmp_path, INCONSISTENT)
    (tmp_path / "out" / "ubuntu" / "pool" / "a.deb").unlink()
    assert main([*base, "check", "--slug", "ubuntu", "--index"]) == 11


def test_import_warns_about_findings_of_the_sender(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = Config(
        export_dir=tmp_path / "inbox",
        mirror_root=tmp_path / "mirror",
        state_dir=tmp_path / "state",
        staging_dir=tmp_path / "mirror" / ".mirrorhub-import",
    )
    export = build_export(config.export_dir, "20261101T000000Z", "full", INCONSISTENT)
    manifest_path = export / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["index_check"] = {
        "mode": "warn",
        "formats": ["apt"],
        "indices": 1,
        "references": 2,
        "findings": 1,
        "kinds": {"missing": 1},
        "lines": ["missing: pool/x.deb (from Packages)"],
    }
    manifest_path.write_text(json.dumps(manifest, sort_keys=True))
    refresh(export)

    with caplog.at_level("WARNING", logger="mirrorhub.importer"):
        outcome = import_export(export, config, Options())
    assert outcome.status == "applied"
    assert "published despite index check findings" in caplog.text


def test_no_warning_without_findings(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    config = Config(
        export_dir=tmp_path / "inbox",
        mirror_root=tmp_path / "mirror",
        state_dir=tmp_path / "state",
        staging_dir=tmp_path / "mirror" / ".mirrorhub-import",
    )
    export = build_export(config.export_dir, "20261101T000000Z", "full", CONSISTENT)
    with caplog.at_level("WARNING", logger="mirrorhub.importer"):
        import_export(export, config, Options())
    assert "index check" not in caplog.text
    assert ID1 in str(export)


def test_import_index_checks_after_importing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = tmp_path / "importer.toml"
    settings.write_text(
        'export_dir = "in"\nmirror_root = "out"\nstate_dir = "st"\nevents_dir = "ev"\n'
        'reports_dir = "rep"\n'
    )
    base = ["--config", str(settings)]
    build_export(tmp_path / "in", "20261101T000000Z", "full", INCONSISTENT)
    build_export(tmp_path / "in", "20261101T000000Z", "full", CONSISTENT, slug="arch")

    assert main([*base, "import", "--all", "--dry-run", "--index"]) == 0
    assert not (tmp_path / "ev").is_dir() or _events(tmp_path, "index_check") == []

    assert main([*base, "import", "--all", "--index"]) == 12
    output = capsys.readouterr().out
    assert "index ok arch: 1 files named by 1 indices (apt)" in output
    assert "missing: pool/x.deb (from Packages)" in output
    assert (tmp_path / "rep" / "ubuntu" / "index.txt").read_text().startswith("missing: ")
    events = _events(tmp_path, "index_check")
    assert sorted((event["repo"], event["origin"], event["findings"]) for event in events) == [
        ("arch", "import", 0),
        ("ubuntu", "import", 1),
    ]
    runs = _events(tmp_path, "import_run")
    assert runs[-1]["exit_code"] == 12

    # nothing pending: the indices are checked again, without --index not at all
    assert main([*base, "import", "--slug", "ubuntu", "--index"]) == 12
    assert main([*base, "import", "--slug", "ubuntu"]) == 0


def test_docker_image_gets_every_package_of_the_pyz() -> None:
    """Dockerfile.importer copies what scripts/build_importer.py packs (0.10.0 bug)."""
    root = Path(__file__).resolve().parents[1]
    dockerfile = (root / "Dockerfile.importer").read_text(encoding="utf-8")
    script = (root / "scripts" / "build_importer.py").read_text(encoding="utf-8")
    for package in ("importer", "indexcheck"):
        assert f'SOURCE / "{package}"' in script
        assert f"COPY src/mirrorhub/{package} src/mirrorhub/{package}" in dockerfile
    assert "src/mirrorhub/security/fido2.py src/mirrorhub/security/" in dockerfile
    assert "pip install --no-cache-dir --require-hashes" in dockerfile
