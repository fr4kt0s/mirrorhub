"""Upstream signature check in the export job, after a sync and on the job page."""

from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from gpg_helpers import HAVE_GPG, Signer, make_signer, signed_apt_tree
from mirrorhub.db import get_engine
from mirrorhub.export import job as engine
from mirrorhub.export import signatures
from mirrorhub.export.manifest import ExportError
from mirrorhub.models import AuditLog, Export, Job, Repository
from mirrorhub.queue import claim
from mirrorhub.services import export_jobs
from mirrorhub.settings import Settings
from mirrorhub.sync.result import SyncResult, SyncStatus
from mirrorhub.verify import verify
from mirrorhub.worker import main as worker_main
from mirrorhub.worker.main import _execute
from mirrorhub.worker.runner import RunResult

pytestmark = pytest.mark.skipif(not HAVE_GPG, reason="needs gpg and gpgv")


@pytest.fixture(scope="module")
def signer(tmp_path_factory: pytest.TempPathFactory) -> Signer:
    return make_signer(tmp_path_factory.mktemp("gpg") / "home")


def _pulse(_pct: float | None, _text: str) -> None:
    pass


def _repository(
    settings: Settings,
    signer: Signer,
    *,
    signature_check: str = "block",
    user: str = "good@example.org",
    key: str | None = "good@example.org",
    date: str = "Sat, 05 Dec 2026 10:00:00 UTC",
    **fields: Any,
) -> Repository:
    repo = Repository(
        slug="noble",
        name="Noble",
        kind="apt",
        tool="wget",
        export_format="tar",
        signature_check=signature_check,
        **fields,
    )
    with Session(get_engine()) as db:
        db.add(repo)
        db.commit()
        db.refresh(repo)
        detached = Repository(**repo.model_dump())
    signed_apt_tree(settings.data_dir / repo.slug, signer, user=user, date=date)
    if key is not None:
        signer.export(settings.gnupg_dir / "trustedkeys.gpg", key)
    return detached


def _job(repo: Repository, **params: object) -> Job:
    with Session(get_engine()) as db:
        row = Job(repo_id=repo.id or 0, type="export", tool="export", params=params)
        db.add(row)
        db.commit()
        db.refresh(row)
        return Job(**row.model_dump())


def _manifest(settings: Settings, repo: Repository, export_id: str) -> dict[str, Any]:
    directory = settings.export_dir / repo.slug / export_id
    verify(directory)
    value = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))
    assert isinstance(value, dict)
    return value


def _published(settings: Settings, repo: Repository) -> list[Path]:
    return sorted((settings.export_dir / repo.slug).glob("*/.done"))


def test_signed_repository_is_published_with_the_signature_result(
    configured: Settings, signer: Signer
) -> None:
    repo = _repository(configured, signer)
    export_id = engine.execute(_job(repo), repo, configured, _pulse)
    result = _manifest(configured, repo, export_id)["index_check"]
    assert result["findings"] == 0
    release = result["signatures"]["releases"]["dists/noble/InRelease"]
    assert release["status"] == "ok"
    assert release["fingerprints"] == [signer.good]
    assert result["signatures"]["newest_date"] == "2026-12-05T10:00:00Z"
    state = signatures.load_state(signatures.state_path(configured.state_dir, repo.slug))
    assert state == {"dists/noble/InRelease": "2026-12-05T10:00:00+00:00"}


def test_unknown_key_blocks_in_block_and_is_recorded_in_warn(
    configured: Settings, signer: Signer
) -> None:
    repo = _repository(configured, signer, user="other@example.org")
    with pytest.raises(ExportError, match=r"unverified: dists/noble/InRelease"):
        engine.execute(_job(repo), repo, configured, _pulse)
    assert _published(configured, repo) == []

    export_id = engine.execute(_job(repo, signature_check="warn"), repo, configured, _pulse)
    result = _manifest(configured, repo, export_id)["index_check"]
    assert result["kinds"] == {"unverified": 1}


def test_allowed_signing_keys_restrict_the_keyring(configured: Settings, signer: Signer) -> None:
    """A valid signature by a keyring key that is not allowed is an integrity failure."""
    repo = _repository(configured, signer, signature_check="warn", signing_keys=[signer.other])
    signer.export(configured.gnupg_dir / "trustedkeys.gpg", "good@example.org", "other@example.org")
    with pytest.raises(engine.IndexCheckFailed) as excinfo:
        engine.execute(_job(repo, index_check="warn"), repo, configured, _pulse)
    assert excinfo.value.integrity
    assert "not allowed" in str(excinfo.value)
    assert _published(configured, repo) == []

    allowed = Repository(**{**repo.model_dump(), "signing_keys": [signer.good]})
    export_id = engine.execute(_job(allowed), allowed, configured, _pulse)
    release = _manifest(configured, allowed, export_id)["index_check"]["signatures"]
    assert release["releases"]["dists/noble/InRelease"]["status"] == "ok"


def test_bad_signature_blocks_even_in_warn(configured: Settings, signer: Signer) -> None:
    repo = _repository(configured, signer, signature_check="warn")
    path = configured.data_dir / repo.slug / "dists/noble/InRelease"
    path.write_bytes(path.read_bytes().replace(b"Suite: noble", b"Suite: evil!"))
    with pytest.raises(engine.IndexCheckFailed) as excinfo:
        engine.execute(_job(repo, index_check="warn"), repo, configured, _pulse)
    assert excinfo.value.integrity
    assert str(excinfo.value).startswith(signatures.INTEGRITY_PREFIX)
    with Session(get_engine()) as db:
        assert db.exec(select(Export)).all() == []


def test_rollback_blocks_and_can_be_accepted(
    configured: Settings, signer: Signer, admin: TestClient, csrf_token: str
) -> None:
    repo = _repository(configured, signer)
    state = signatures.state_path(configured.state_dir, repo.slug)
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(
        json.dumps({"version": 1, "dates": {"dists/noble/InRelease": "2026-12-06T00:00:00+00:00"}}),
        encoding="utf-8",
    )
    job_id = export_jobs.enqueue(repo.id or 0, mode="full", actor="test")
    claimed = claim.claim_next(worker_id="sig-test", tool="export", limit=4)
    assert claimed is not None
    _execute(claimed, "sig-test", configured, threading.Event())
    with Session(get_engine()) as db:
        job = db.get(Job, job_id)
        assert job is not None and job.status == "failed"
        assert job.error_summary.startswith(signatures.INTEGRITY_PREFIX)
        assert "rollback: dists/noble/InRelease" in job.error_summary
        log_text = Path(job.log_path).read_text(encoding="utf-8")
    assert "# export refused: upstream signature check (integrity)" in log_text

    page = admin.get(f"/jobs/{job_id}").text
    assert "Export anyway (" not in page  # the button; the explanation names it
    assert "Accept the older state" in page
    response = admin.post(
        f"/repos/{repo.id}/signature-state/reset?job={job_id}",
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == f"/jobs/{job_id}"
    assert not state.exists()
    with Session(get_engine()) as db:
        actions = [row.action for row in db.exec(select(AuditLog)).all()]
    assert "repo.signature_state_reset" in actions

    engine.execute(_job(repo, mode="full"), repo, configured, _pulse)
    assert len(_published(configured, repo)) == 1


def test_release_replaced_after_the_check_is_refused(
    configured: Settings, signer: Signer, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(configured, signer, signature_check="warn")
    original = signatures.changed_after_verification

    def replaced(outcome: signatures.Outcome | None, inventory: Any) -> Any:
        inventory["dists/noble/InRelease"]["sha256"] = "0" * 64
        return original(outcome, inventory)

    monkeypatch.setattr(signatures, "changed_after_verification", replaced)
    with pytest.raises(engine.IndexCheckFailed, match=r"changed: dists/noble/InRelease"):
        engine.execute(_job(repo, mode="full"), repo, configured, _pulse)


def test_off_skips_the_check(configured: Settings, signer: Signer) -> None:
    repo = _repository(configured, signer, signature_check="off", key=None)
    export_id = engine.execute(_job(repo), repo, configured, _pulse)
    result = _manifest(configured, repo, export_id)["index_check"]
    assert "signatures" not in result
    assert result["findings"] == 0


def test_export_anyway_passes_signature_warn(
    configured: Settings, signer: Signer, admin: TestClient, csrf_token: str
) -> None:
    repo = _repository(configured, signer, user="other@example.org")
    job_id = export_jobs.enqueue(repo.id or 0, mode="incr", actor="test")
    claimed = claim.claim_next(worker_id="sig-test", tool="export", limit=4)
    assert claimed is not None
    _execute(claimed, "sig-test", configured, threading.Event())
    page = admin.get(f"/jobs/{job_id}").text
    assert "Export anyway (incr)" in page
    assert 'name="signature_check" value="warn"' in page

    response = admin.post(
        f"/exports/{repo.id}/start",
        data={"mode": "incr", "index_check": "warn", "signature_check": "warn"},
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert response.status_code == 303
    new_id = int(response.headers["location"].rsplit("/", 1)[1])
    with Session(get_engine()) as db:
        job = db.get(Job, new_id)
        assert job is not None
        assert job.params == {"mode": "incr", "index_check": "warn", "signature_check": "warn"}
    bad = admin.post(
        f"/exports/{repo.id}/start",
        data={"mode": "incr", "signature_check": "off"},
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert bad.status_code == 400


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


def test_sync_with_a_bad_signature_is_synced_again(
    configured: Settings, signer: Signer, monkeypatch: pytest.MonkeyPatch
) -> None:
    policy = {
        "max_attempts": 2,
        "backoff": "fixed",
        "base_seconds": 60,
        "max_seconds": 60,
        "retryable_exit_codes": [],
    }
    repo = _repository(
        configured, signer, signature_check="warn", chain_export=True, retry_policy=policy
    )
    path = configured.data_dir / repo.slug / "dists/noble/InRelease"
    path.write_bytes(path.read_bytes().replace(b"Suite: noble", b"Suite: evil!"))
    monkeypatch.setattr(
        worker_main, "_build_sync_plan", lambda *_args: (None, _Adapter(), None, datetime.now())
    )
    monkeypatch.setattr(worker_main, "Runner", _Runner)
    with Session(get_engine()) as db:
        db.add(Job(repo_id=repo.id or 0, type="sync", tool="wget", max_attempts=2))
        db.commit()
    claimed = claim.claim_next(worker_id="sync-test", tool="wget", limit=4)
    assert claimed is not None
    _execute(claimed, "sync-test", configured, threading.Event())
    with Session(get_engine()) as db:
        jobs = list(db.exec(select(Job)).all())
    assert [(job.type, job.status, job.attempt) for job in jobs] == [("sync", "queued", 2)]
    assert jobs[0].error_summary.startswith(signatures.INTEGRITY_PREFIX)
