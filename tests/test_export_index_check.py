"""Index check in the export job: block, warn, off and the per-run override."""

import hashlib
import json
from pathlib import Path

import pytest
from sqlmodel import Session, select

from mirrorhub.db import get_engine
from mirrorhub.export import job as engine
from mirrorhub.export.manifest import ExportError
from mirrorhub.models import Export, Job, Repository
from mirrorhub.settings import Settings
from mirrorhub.verify import verify

DEB = b"debian package" * 64


def _pulse(_pct: float | None, _text: str) -> None:
    pass


def _packages(data: bytes) -> bytes:
    return (
        "Package: tool\nVersion: 1\nFilename: pool/tool_1_all.deb\n"
        f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n\n"
    ).encode()


def _repository(settings: Settings, index_check: str = "block") -> Repository:
    repo = Repository(
        slug="flat",
        name="Flat",
        kind="apt",
        tool="wget",
        export_format="tar",
        index_check=index_check,
    )
    with Session(get_engine()) as db:
        db.add(repo)
        db.commit()
        db.refresh(repo)
        detached = Repository(**repo.model_dump())
    root = settings.data_dir / repo.slug
    (root / "pool").mkdir(parents=True)
    (root / "pool/tool_1_all.deb").write_bytes(DEB)
    (root / "Packages").write_bytes(_packages(DEB))
    return detached


def _job(repo: Repository, **params: object) -> Job:
    with Session(get_engine()) as db:
        row = Job(repo_id=repo.id or 0, type="export", tool="export", params=params)
        db.add(row)
        db.commit()
        db.refresh(row)
        return Job(**row.model_dump())


def _published(settings: Settings, repo: Repository) -> list[Path]:
    return sorted((settings.export_dir / repo.slug).glob("*/.done"))


def _manifest(settings: Settings, repo: Repository, export_id: str) -> dict[str, object]:
    directory = settings.export_dir / repo.slug / export_id
    verify(directory)
    value = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def test_consistent_repository_is_published_with_the_result(configured: Settings) -> None:
    repo = _repository(configured)
    export_id = engine.execute(_job(repo), repo, configured, _pulse)
    result = _manifest(configured, repo, export_id)["index_check"]
    assert isinstance(result, dict)
    assert result["mode"] == "block"
    assert result["formats"] == ["apt"]
    assert result["references"] == 1
    assert result["findings"] == 0


def test_missing_file_blocks_before_packing(configured: Settings) -> None:
    repo = _repository(configured)
    (configured.data_dir / repo.slug / "pool/tool_1_all.deb").unlink()
    with pytest.raises(ExportError, match=r"index check found 1 problem.*missing: pool/tool"):
        engine.execute(_job(repo), repo, configured, _pulse)
    assert _published(configured, repo) == []
    with Session(get_engine()) as db:
        assert db.exec(select(Export)).all() == []  # stopped before the export record


def test_different_content_blocks_after_packing(configured: Settings) -> None:
    """Same size, other content: found once the digests are known (while packing)."""
    repo = _repository(configured)
    (configured.data_dir / repo.slug / "pool/tool_1_all.deb").write_bytes(DEB.upper())
    with pytest.raises(ExportError, match=r"sha256: pool/tool_1_all\.deb"):
        engine.execute(_job(repo, mode="full"), repo, configured, _pulse)
    assert _published(configured, repo) == []
    with Session(get_engine()) as db:
        assert [row.status for row in db.exec(select(Export)).all()] == ["failed"]


def test_warn_publishes_with_findings(configured: Settings) -> None:
    repo = _repository(configured, index_check="warn")
    (configured.data_dir / repo.slug / "pool/tool_1_all.deb").unlink()
    export_id = engine.execute(_job(repo), repo, configured, _pulse)
    result = _manifest(configured, repo, export_id)["index_check"]
    assert isinstance(result, dict)
    assert result["mode"] == "warn"
    assert result["findings"] == 1
    assert result["kinds"] == {"missing": 1}
    assert result["lines"] == ["missing: pool/tool_1_all.deb (from Packages)"]


def test_job_override_exports_anyway(configured: Settings) -> None:
    repo = _repository(configured)
    (configured.data_dir / repo.slug / "pool/tool_1_all.deb").unlink()
    export_id = engine.execute(_job(repo, index_check="warn"), repo, configured, _pulse)
    result = _manifest(configured, repo, export_id)["index_check"]
    assert isinstance(result, dict)
    assert result["mode"] == "warn"
    assert result["findings"] == 1


def test_off_does_not_read_indices(configured: Settings) -> None:
    repo = _repository(configured, index_check="off")
    (configured.data_dir / repo.slug / "pool/tool_1_all.deb").unlink()
    export_id = engine.execute(_job(repo), repo, configured, _pulse)
    assert _manifest(configured, repo, export_id)["index_check"] == {"mode": "off"}


def test_invalid_mode_is_refused(configured: Settings) -> None:
    repo = _repository(configured)
    with pytest.raises(ExportError, match="invalid index check mode"):
        engine.execute(_job(repo, index_check="maybe"), repo, configured, _pulse)
