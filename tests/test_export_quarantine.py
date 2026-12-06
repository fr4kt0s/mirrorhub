"""Quarantine in the workers and on the Quarantine page (integrity check, phase 2c)."""

from __future__ import annotations

import hashlib
import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlmodel import Session, select

from mirrorhub.db import get_engine
from mirrorhub.export import quarantine, signatures
from mirrorhub.models import AuditLog, Job, Repository
from mirrorhub.queue import claim
from mirrorhub.services import export_jobs, notify
from mirrorhub.settings import Settings
from mirrorhub.sync.result import SyncResult, SyncStatus
from mirrorhub.worker import main as worker_main
from mirrorhub.worker.main import _execute
from mirrorhub.worker.runner import RunResult

DEB = b"debian package" * 64
EVIL = DEB.upper()  # same size, other content


def _packages(data: bytes) -> bytes:
    return (
        "Package: tool\nVersion: 1\nFilename: pool/tool_1_all.deb\n"
        f"Size: {len(data)}\nSHA256: {hashlib.sha256(data).hexdigest()}\n\n"
    ).encode()


def _repository(settings: Settings, **fields: Any) -> Repository:
    policy = {
        "max_attempts": 3,
        "backoff": "fixed",
        "base_seconds": 60,
        "max_seconds": 60,
        "retryable_exit_codes": [],
    }
    repo = Repository(
        slug="flat",
        name="Flat",
        kind="apt",
        tool="wget",
        upstream_host="mirror.example.org",
        upstream_root="/flat",
        export_format="tar",
        retry_policy=policy,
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


def _upstream(settings: Settings, served: bytes) -> type:
    """A runner that 'downloads' the package as the upstream serves it."""

    class Runner:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def run(self) -> RunResult:
            (settings.data_dir / "flat/pool/tool_1_all.deb").write_bytes(served)
            return RunResult(exit_code=0, cancelled=False)

    return Runner


def _run_sync(settings: Settings, monkeypatch: pytest.MonkeyPatch, served: bytes) -> None:
    monkeypatch.setattr(
        worker_main, "_build_sync_plan", lambda *_args: (None, _Adapter(), None, datetime.now())
    )
    monkeypatch.setattr(worker_main, "Runner", _upstream(settings, served))
    claimed = claim.claim_next(worker_id="q-test", tool="wget", limit=4)
    assert claimed is not None
    _execute(claimed, "q-test", settings, threading.Event())


def _jobs() -> list[Job]:
    with Session(get_engine()) as db:
        return list(db.exec(select(Job).order_by(Job.id)).all())  # type: ignore[arg-type]


def _file_channel() -> None:
    with Session(get_engine()) as db:
        channel = notify.create_channel(
            db, name="files", channel_type="file", config={}, actor="test"
        )
        notify.create_rule(
            db, channel_id=channel.id or 0, event="quarantine", repo_id=None, actor="test"
        )


def test_tampered_download_is_quarantined_and_synced_again(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(configured, index_check="warn")  # integrity blocks even in warn
    _file_channel()
    with Session(get_engine()) as db:
        db.add(Job(repo_id=repo.id or 0, type="sync", tool="wget", max_attempts=3))
        db.commit()
    _run_sync(configured, monkeypatch, EVIL)

    [job] = _jobs()
    assert (job.status, job.attempt) == ("queued", 2)
    assert job.error_summary.startswith(signatures.INTEGRITY_PREFIX)
    assert not (configured.data_dir / "flat/pool/tool_1_all.deb").exists()
    [incident] = quarantine.list_incidents(configured.quarantine_dir)
    assert incident.job_id == job.id
    assert [entry["path"] for entry in incident.files] == ["pool/tool_1_all.deb"]
    assert incident.files[0]["sha256"] == hashlib.sha256(EVIL).hexdigest()
    log_text = Path(job.log_path).read_text(encoding="utf-8")
    assert "quarantine: 1 file(s) quarantined" in log_text
    notify.deliver_due()
    [event_file] = sorted((configured.export_dir / "_events").glob("*-quarantine-flat-*.json"))
    event = json.loads(event_file.read_text(encoding="utf-8"))
    assert event["state"] == "open" and event["incident"] == incident.incident_id
    assert event["files"][0]["path"] == "pool/tool_1_all.deb"

    # Second attempt: the upstream now serves the right file.
    with Session(get_engine()) as db:
        row = db.get(Job, job.id)
        assert row is not None
        row.next_run_at = datetime(2000, 1, 1)
        db.add(row)
        db.commit()
    _run_sync(configured, monkeypatch, DEB)
    [job] = _jobs()
    assert job.status == "succeeded"


def test_upstream_serving_the_file_wrong_again_fails_the_sync(
    configured: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = _repository(configured)
    with Session(get_engine()) as db:
        db.add(Job(repo_id=repo.id or 0, type="sync", tool="wget", max_attempts=3))
        db.commit()
    _run_sync(configured, monkeypatch, EVIL)
    with Session(get_engine()) as db:
        row = db.get(Job, _jobs()[0].id)
        assert row is not None
        row.next_run_at = datetime(2000, 1, 1)
        db.add(row)
        db.commit()
    _run_sync(configured, monkeypatch, EVIL)
    [job] = _jobs()
    assert job.status == "failed"
    assert "serves 1 file(s) again" in job.error_summary
    assert "use another mirror" in job.error_summary
    [incident] = quarantine.list_incidents(configured.quarantine_dir)
    assert [entry["attempt"] for entry in incident.files] == [1, 2]


def test_export_with_a_wrong_digest_queues_a_sync(configured: Settings) -> None:
    repo = _repository(configured)
    (configured.data_dir / "flat/pool/tool_1_all.deb").write_bytes(EVIL)
    job_id = export_jobs.enqueue(repo.id or 0, mode="full", actor="test")
    claimed = claim.claim_next(worker_id="q-test", tool="export", limit=4)
    assert claimed is not None
    _execute(claimed, "q-test", configured, threading.Event())
    jobs = _jobs()
    export = next(job for job in jobs if job.id == job_id)
    assert export.status == "failed"
    assert export.error_summary.startswith(signatures.INTEGRITY_PREFIX)
    [sync] = [job for job in jobs if job.type == "sync"]
    assert sync.status == "queued" and sync.params == {"after_integrity_failure": job_id}
    # The export worker reads the mirror only: nothing was moved by it.
    assert (configured.data_dir / "flat/pool/tool_1_all.deb").exists()


def test_quarantine_page(
    configured: Settings, monkeypatch: pytest.MonkeyPatch, admin: TestClient, csrf_token: str
) -> None:
    repo = _repository(configured)
    with Session(get_engine()) as db:
        db.add(Job(repo_id=repo.id or 0, type="sync", tool="wget", max_attempts=3))
        db.commit()
    _run_sync(configured, monkeypatch, EVIL)
    [incident] = quarantine.list_incidents(configured.quarantine_dir)
    base = f"/quarantine/flat/{incident.incident_id}"

    assert "1 open" in admin.get("/").text
    listing = admin.get("/quarantine").text
    assert incident.incident_id in listing and ">open<" in listing
    page = admin.get(base).text
    assert "pool/tool_1_all.deb" in page and "Mark investigated" in page

    download = admin.get(f"{base}/download/files.tar")
    assert download.status_code == 200
    assert download.headers["content-type"] == "application/x-tar"
    assert admin.get(f"{base}/download/state.json").status_code == 404
    assert admin.get("/quarantine/flat/..%2F..%2Fetc").status_code == 404

    empty = admin.post(
        f"{base}/investigated", data={"note": " "}, headers={"X-CSRF-Token": csrf_token}
    )
    assert empty.status_code == 400
    done = admin.post(
        f"{base}/investigated",
        data={"note": "upstream mirror served a stale pool; reported"},
        headers={"X-CSRF-Token": csrf_token},
        follow_redirects=False,
    )
    assert done.status_code == 303
    [incident] = quarantine.list_incidents(configured.quarantine_dir)
    assert not incident.open and incident.state["by"] == "admin"
    assert "1 open" not in admin.get("/").text
    with Session(get_engine()) as db:
        actions = [row.action for row in db.exec(select(AuditLog)).all()]
    assert "quarantine.download" in actions and "quarantine.investigated" in actions


def test_unreferenced_package_is_a_hint_in_the_manifest(configured: Settings) -> None:
    from mirrorhub.export import job as engine
    from mirrorhub.verify import verify

    repo = _repository(configured)
    (configured.data_dir / "flat/pool/stray_2_all.deb").write_bytes(b"not in any index")
    with Session(get_engine()) as db:
        row = Job(repo_id=repo.id or 0, type="export", tool="export", params={"mode": "full"})
        db.add(row)
        db.commit()
        db.refresh(row)
        job = Job(**row.model_dump())
    export_id = engine.execute(job, repo, configured, lambda _p, _t: None)
    directory = configured.export_dir / repo.slug / export_id
    verify(directory)
    result = json.loads((directory / "manifest.json").read_text(encoding="utf-8"))["index_check"]
    assert result["findings"] == 0
    assert result["unreferenced"] == {"count": 1, "lines": ["pool/stray_2_all.deb"]}
