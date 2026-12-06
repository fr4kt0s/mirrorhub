"""Index check in the export job: block, warn, off and the per-run override."""

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from mirrorhub import indexcheck
from mirrorhub.db import get_engine
from mirrorhub.export import job as engine
from mirrorhub.export.manifest import ExportError
from mirrorhub.models import Export, Job, RepoLock, Repository
from mirrorhub.queue import claim
from mirrorhub.services import export_jobs
from mirrorhub.settings import Settings
from mirrorhub.sync.result import SyncResult, SyncStatus
from mirrorhub.verify import verify
from mirrorhub.worker import main as worker_main
from mirrorhub.worker.main import _execute
from mirrorhub.worker.runner import RunResult

DEB = b"debian package" * 64


def _pulse(_pct: float | None, _text: str) -> None:
    pass


def _packages(data: bytes) -> bytes:
    return (
        "Package: tool\nVersion: 1\nFilename: pool/tool_1_all.deb\n"
        f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n\n"
    ).encode()


def _repository(settings: Settings, index_check: str = "block", **fields: Any) -> Repository:
    repo = Repository(
        slug="flat",
        name="Flat",
        kind="apt",
        tool="wget",
        export_format="tar",
        index_check=index_check,
        **fields,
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


# ---------------------------------------------------------------- worker and web


def _queued_failure(settings: Settings) -> tuple[Repository, int]:
    """A block-mode export refused by the worker; return the repository and job id."""
    repo = _repository(settings)
    (settings.data_dir / repo.slug / "pool/tool_1_all.deb").unlink()
    job_id = export_jobs.enqueue(repo.id or 0, mode="incr", actor="test")
    claimed = claim.claim_next(worker_id="index-test", tool="export", limit=4)
    assert claimed is not None
    _execute(claimed, "index-test", settings, threading.Event())
    return repo, job_id


def test_worker_fails_without_retry_and_logs_the_findings(configured: Settings) -> None:
    repo, job_id = _queued_failure(configured)
    with Session(get_engine()) as db:
        job = db.get(Job, job_id)
        assert job is not None
        assert job.status == "failed"
        assert job.attempt == 1
        assert job.error_summary.startswith(indexcheck.MESSAGE_PREFIX)
        assert "missing: pool/tool_1_all.deb" in job.error_summary
        assert db.get(RepoLock, repo.id or 0) is None
        log_text = Path(job.log_path).read_text(encoding="utf-8")
    assert "#   missing: pool/tool_1_all.deb (from Packages)" in log_text
    assert "# export refused: index or signature check (mode block)" in log_text


def test_export_anyway_from_the_job_page(
    configured: Settings, admin: TestClient, csrf_token: str
) -> None:
    repo, job_id = _queued_failure(configured)
    page = admin.get(f"/jobs/{job_id}")
    assert page.status_code == 200
    assert "Export anyway (incr)" in page.text

    response = admin.post(
        f"/exports/{repo.id}/start",
        data={"mode": "incr", "index_check": "warn"},
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    new_id = int(response.headers["location"].rsplit("/", 1)[1])
    with Session(get_engine()) as db:
        job = db.get(Job, new_id)
        assert job is not None
        assert job.params == {"mode": "incr", "index_check": "warn"}

    claimed = claim.claim_next(worker_id="index-test", tool="export", limit=4)
    assert claimed is not None
    _execute(claimed, "index-test", configured, threading.Event())
    assert len(_published(configured, repo)) == 1
    assert "Export anyway" not in admin.get(f"/jobs/{new_id}").text


def test_export_anyway_only_accepts_warn(admin: TestClient, csrf_token: str) -> None:
    response = admin.post(
        "/exports/1/start",
        data={"mode": "incr", "index_check": "off"},
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 400


def test_override_refused_while_an_export_is_queued(configured: Settings) -> None:
    repo = _repository(configured)
    export_jobs.enqueue(repo.id or 0, mode="incr", actor="test")
    with pytest.raises(ExportError, match="already queued or running"):
        export_jobs.enqueue(repo.id or 0, mode="incr", actor="test", index_check="warn")


# ---------------------------------------------------------------- after a sync


class _Adapter:
    def interpret_result(
        self, _plan: Any, result: RunResult, started: datetime, finished: datetime
    ) -> SyncResult:
        return SyncResult(
            status=SyncStatus.SUCCEEDED,
            started_at=started,
            finished_at=finished,
            exit_code=result.exit_code,
        )


class _Runner:
    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        pass

    def run(self) -> RunResult:
        return RunResult(exit_code=0, cancelled=False)


def _sync(
    configured: Settings,
    monkeypatch: pytest.MonkeyPatch,
    *,
    missing: bool,
    index_check: str = "block",
    max_attempts: int = 3,
) -> tuple[Repository, list[Job]]:
    policy = {
        "max_attempts": max_attempts,
        "backoff": "fixed",
        "base_seconds": 60,
        "max_seconds": 60,
        "retryable_exit_codes": [],
    }
    repo = _repository(configured, index_check=index_check, chain_export=True, retry_policy=policy)
    if missing:
        (configured.data_dir / repo.slug / "pool/tool_1_all.deb").unlink()
    monkeypatch.setattr(
        worker_main, "_build_sync_plan", lambda *_args: (None, _Adapter(), None, datetime.now())
    )
    monkeypatch.setattr(worker_main, "Runner", _Runner)
    with Session(get_engine()) as db:
        db.add(Job(repo_id=repo.id or 0, type="sync", tool="wget", max_attempts=max_attempts))
        db.commit()
    claimed = claim.claim_next(worker_id="sync-test", tool="wget", limit=4)
    assert claimed is not None
    _execute(claimed, "sync-test", configured, threading.Event())
    with Session(get_engine()) as db:
        return repo, list(db.exec(select(Job).order_by(Job.id)).all())  # type: ignore[arg-type]


def test_consistent_sync_chains_its_export(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, jobs = _sync(configured, monkeypatch, missing=False)
    assert [(job.type, job.status) for job in jobs] == [("sync", "succeeded"), ("export", "queued")]
    assert jobs[0].error_summary == ""


def test_inconsistent_sync_is_retried_without_export(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, jobs = _sync(configured, monkeypatch, missing=True)
    assert [(job.type, job.status, job.attempt) for job in jobs] == [("sync", "queued", 2)]
    assert jobs[0].error_summary.startswith(indexcheck.MESSAGE_PREFIX)
    assert list(configured.manifest_dir.glob("sync-*.json")) == []
    log_text = Path(jobs[0].log_path).read_text(encoding="utf-8")
    assert "#   missing: pool/tool_1_all.deb (from Packages)" in log_text
    assert "syncing again in 60 s" in log_text


def test_inconsistent_sync_fails_on_the_last_attempt(
    configured: Settings, monkeypatch: pytest.MonkeyPatch, admin: TestClient
) -> None:
    _repo, jobs = _sync(configured, monkeypatch, missing=True, max_attempts=1)
    assert [(job.type, job.status) for job in jobs] == [("sync", "failed")]
    assert "Export anyway (incr)" in admin.get(f"/jobs/{jobs[0].id}").text


def test_sync_in_warn_mode_succeeds_and_chains(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repo, jobs = _sync(configured, monkeypatch, missing=True, index_check="warn")
    assert [(job.type, job.status) for job in jobs] == [("sync", "succeeded"), ("export", "queued")]
    assert jobs[0].error_summary.startswith("sync succeeded; index check (warn): ")
