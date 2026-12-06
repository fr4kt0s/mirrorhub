"""Worker loop for sync and export jobs."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import logging
import os
import secrets
import signal
import socket
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FrameType
from typing import TextIO

from sqlmodel import Session

from mirrorhub.db import get_engine, immediate_session, wait_for_schema
from mirrorhub.enums import NotifyEvent, Tool
from mirrorhub.export import job as export_engine
from mirrorhub.export import quarantine, rehash, signatures
from mirrorhub.export.manifest import ExportError
from mirrorhub.healthcheck import WORKER_ALIVE_FILE
from mirrorhub.logging_conf import configure_logging
from mirrorhub.models import Job, RepoLock, Repository, utcnow
from mirrorhub.queue import claim
from mirrorhub.queue import retry as retry_policy
from mirrorhub.queue.claim import ClaimedJob
from mirrorhub.security.validators import validate_slug
from mirrorhub.services import audit, export_jobs, logs, notify
from mirrorhub.services import jobs as jobsvc
from mirrorhub.settings import Settings, get_settings
from mirrorhub.sync.adapters import (
    DebmirrorAdapter,
    FtpsyncAdapter,
    RsyncAdapter,
    WgetAdapter,
)
from mirrorhub.sync.context import SyncExecutionContext
from mirrorhub.sync.errors import SyncConfigurationError
from mirrorhub.sync.factory import build_sync_plan
from mirrorhub.sync.plan import (
    DebmirrorPlan,
    FtpsyncPlan,
    RsyncPlan,
    WgetPlan,
)
from mirrorhub.sync.result import SyncStatus
from mirrorhub.worker import builders
from mirrorhub.worker.runner import Runner

log = logging.getLogger("mirrorhub.worker")
SYNC_TOOLS = (Tool.FTPSYNC, Tool.RSYNC, Tool.DEBMIRROR, Tool.WGET)
TOOLS = ("debmirror", "rsync", "wget", "ftpsync", "export")
POLL_SECONDS = 3.0


class LeaseLost(RuntimeError):
    """The database no longer assigns the job to this worker."""


class ExportCancelled(RuntimeError):
    """An operator cancelled an export before publication."""


@contextlib.contextmanager
def repository_guard(settings: Settings, repo_id: int) -> Iterator[bool]:
    """Hold the repository's file lock for the block; yield False if it is taken.

    The second guard next to the database's repository lock: no two jobs change or
    read the same tree at the same time, even across worker containers.
    """
    directory = settings.state_dir / "repo-guards"
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / f"{repo_id}.lock").open("a+b") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class Lease:
    """Maintain queue ownership independently of tool output."""

    def __init__(
        self,
        job_id: int,
        worker_id: str,
        settings: Settings,
        stopping: threading.Event,
    ) -> None:
        self.job_id = job_id
        self.worker_id = worker_id
        self.settings = settings
        self.stopping = stopping
        self.lost = threading.Event()
        self.closed = threading.Event()
        self.publication_started = False
        self._progress_lock = threading.Lock()
        self._pct: float | None = None
        self._text = ""
        self._last_cancel_check = 0.0
        self._cancelled = False
        self.thread = threading.Thread(
            target=self._loop,
            name=f"job-{job_id}-lease",
            daemon=True,
        )

    def _loop(self) -> None:
        while not self.closed.is_set():
            try:
                with self._progress_lock:
                    pct, text = self._pct, self._text
                owned = claim.heartbeat(
                    self.job_id,
                    self.worker_id,
                    progress_pct=pct,
                    progress_text=text,
                )
                if not owned:
                    self.lost.set()
                    return
            except Exception:
                log.exception("job heartbeat failed")
                self.lost.set()
                return

            self.closed.wait(self.settings.heartbeat_interval_s)

    def cancelled(self) -> bool:
        """Return True if the job should stop (ownership lost, worker stopping, cancel asked)."""
        if self.lost.is_set():
            return True
        if self.publication_started:
            return False
        if self.stopping.is_set():
            return True

        now = time.monotonic()
        if now - self._last_cancel_check >= 1:
            self._last_cancel_check = now
            self._cancelled = claim.should_cancel(self.job_id, self.worker_id)
        return self._cancelled

    def update(self, pct: float | None, text: str) -> None:
        """Record progress for the next heartbeat (LeaseLost if the job is no longer ours)."""
        if self.lost.is_set():
            raise LeaseLost("job ownership was lost")
        with self._progress_lock:
            self._pct = pct
            self._text = text[:500]

    def export_pulse(self, pct: float | None, text: str) -> None:
        """Report export progress and raise ExportCancelled if it was cancelled.

        From 98 % on, publication has started and a cancel request is ignored.
        """
        self.update(pct, text)
        if self.cancelled():
            raise ExportCancelled("export cancelled before publication")
        if pct is not None and pct >= 98:
            self.publication_started = True

    def __enter__(self) -> Lease:
        if not claim.heartbeat(self.job_id, self.worker_id):
            raise LeaseLost("job ownership was lost before execution")
        self.thread.start()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_value: object,
        traceback: object,
    ) -> None:
        self.closed.set()
        self.thread.join(timeout=self.settings.heartbeat_interval_s + 35)


def _load(claimed: ClaimedJob) -> tuple[Job, Repository]:
    with Session(get_engine()) as db:
        job = db.get(Job, claimed.id)
        repo = db.get(Repository, claimed.repo_id)
        if job is None or repo is None:
            raise ExportError("job or repository is missing")

        detached_job = Job(**job.model_dump())
        detached_repo = Repository(**repo.model_dump())

    if validate_slug(detached_repo.slug):
        raise ExportError("repository slug is invalid")
    return detached_job, detached_repo


def finish(
    job_id: int,
    worker_id: str,
    *,
    status: str,
    exit_code: int | None,
    summary: str = "",
    retry_delay: int | None = None,
    defer: bool = False,
    chain_snapshot: Path | None = None,
) -> bool:
    """Finalize a job and release its repository lock in one transaction."""
    with immediate_session() as db:
        job = db.get(Job, job_id)
        if (
            job is None
            or job.claimed_by != worker_id
            or job.status not in ("running", "cancelling")
        ):
            return False

        lock = db.get(RepoLock, job.repo_id)
        if lock is None or lock.job_id != job_id or lock.worker_id != worker_id:
            return False

        job.status = status
        job.exit_code = exit_code
        job.error_summary = summary[:500]
        job.claimed_by = None
        job.heartbeat_at = None

        if retry_delay is not None:
            if not defer:
                job.attempt += 1
                job.trigger = "retry"
            job.next_run_at = utcnow() + timedelta(seconds=retry_delay)
            job.started_at = None
            job.finished_at = None
            job.cancel_requested = False
        else:
            job.finished_at = utcnow()
            if status == "succeeded":
                job.progress_pct = 100.0

        db.add(job)
        db.delete(lock)

        if status == "succeeded" and chain_snapshot is not None:
            repo = db.get(Repository, job.repo_id)
            if repo is None:
                raise ExportError("repository disappeared while chaining export")
            chained = Job(
                repo_id=job.repo_id,
                type="export",
                tool="export",
                trigger="chain",
                parent_job_id=job_id,
                requested_by="worker",
                params={
                    "mode": repo.export_mode,
                    "sync_snapshot": str(chain_snapshot),
                },
                max_attempts=int(repo.retry_policy.get("max_attempts", 1)),
            )
            db.add(chained)
            db.flush()
            audit.record(
                db,
                actor="worker",
                action="export.enqueue",
                target_type="job",
                target_id=str(chained.id),
                detail={"parent_job_id": job_id, "repo": repo.slug},
                commit=False,
            )

        audit.record(
            db,
            actor="worker",
            action=f"job.{status}",
            target_type="job",
            target_id=str(job_id),
            detail={
                "exit_code": exit_code,
                "retry_delay": retry_delay,
                "deferred": defer,
            },
            commit=False,
        )
        return True


def _failed(
    claimed: ClaimedJob,
    worker_id: str,
    repo: Repository,
    exit_code: int,
    summary: str,
) -> None:
    policy = dict(repo.retry_policy)
    retryable = claimed.attempt < int(policy.get("max_attempts", 1)) and retry_policy.is_retryable(
        policy, exit_code
    )
    delay = retry_policy.backoff_seconds(policy, claimed.attempt) if retryable else None
    finish(
        claimed.id,
        worker_id,
        status="queued" if retryable else "failed",
        exit_code=exit_code,
        summary=summary,
        retry_delay=delay,
    )


def _log_writer(handle: TextIO) -> export_engine.Note:
    """Return a function writing "# <line>" to an open job log."""

    def write(line: str) -> None:
        handle.write(f"# {line}\n")
        handle.flush()

    return write


def _sync_index_check(
    job: Job,
    repo: Repository,
    settings: Settings,
    lease: Lease,
    log_path: Path,
    snapshot: Path | None,
) -> str:
    """Run the index check after a sync; return the job summary ("" if nothing found).

    Raises IndexCheckFailed when a finding blocks (see _index_retry).
    """
    with log_path.open("a", encoding="utf-8") as handle:
        report = export_engine.check_sync(
            settings, repo, job, lease.export_pulse, _log_writer(handle), snapshot
        )
    if report is None or report.ok:
        return ""
    return f"sync succeeded; index check (warn): {report.message()}"


def _quarantine(
    job: Job,
    repo: Repository,
    settings: Settings,
    failure: export_engine.IndexCheckFailed,
    log_path: Path,
) -> quarantine.Incident | None:
    """Quarantine the files of an integrity failure after a sync; notify (event quarantine).

    A failure to quarantine is logged and does not stop the retry: the files then stay
    in the tree, and the next check finds them again.
    """
    try:
        with log_path.open("a", encoding="utf-8") as handle:
            incident = export_engine.quarantine_findings(
                settings, repo, job, failure, _log_writer(handle)
            )
    except OSError:
        log.exception("quarantine failed", extra={"job_id": job.id, "slug": repo.slug})
        with log_path.open("a", encoding="utf-8") as handle:
            handle.write("# quarantine failed; see the worker log\n")
        return None
    if incident is None:
        return None
    try:
        with Session(get_engine()) as db:
            notify.enqueue(
                db,
                NotifyEvent.QUARANTINE.value,
                title=f"Files quarantined: {repo.slug}",
                message=f"{incident.summary()} (job {job.id}, attempt {job.attempt}).",
                repo_id=repo.id,
                job_id=job.id,
                meta={
                    "time": utcnow().replace(tzinfo=UTC).isoformat(),
                    "repo": repo.slug,
                    "job_id": job.id,
                    "state": "open",
                    "incident": incident.incident_id,
                    "attempt": job.attempt,
                    "repeated": incident.repeated,
                    "files": [
                        {
                            key: entry[key]
                            for key in ("path", "kind", "source", "size", "sha256", "stored")
                        }
                        for entry in incident.files
                    ],
                },
            )
    except Exception:
        log.exception("quarantine notification failed", extra={"job_id": job.id})
    return incident


def _quarantine_repeated(
    claimed: ClaimedJob, worker_id: str, incident: quarantine.Incident, log_path: Path
) -> None:
    """Fail the sync: the upstream served the same files wrong again (no more retries)."""
    first = ", ".join(incident.repeated[:3])
    more = len(incident.repeated) - 3
    summary = (
        f"{signatures.INTEGRITY_PREFIX}; the upstream serves {len(incident.repeated)} "
        f"file(s) again that do not match their signed index ({first}"
        + (f", … and {more} more" if more > 0 else "")
        + f"): use another mirror and inspect quarantine incident {incident.incident_id}"
    )
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"# {summary}\n")
    log.warning("upstream serves quarantined files again", extra={"job_id": claimed.id})
    finish(claimed.id, worker_id, status="failed", exit_code=None, summary=summary)


def _sync_after_integrity_failure(
    job: Job, repo: Repository, failure: export_engine.IndexCheckFailed, log_path: Path
) -> None:
    """Queue a sync after an export found files that differ from their index.

    The export worker reads the mirror only; the sync's check finds the same files
    (their digests are in the hash cache now) and quarantines them.
    """
    if not failure.integrity or not any(
        finding.kind in quarantine.QUARANTINE_KINDS for finding in failure.report.findings
    ):
        return
    try:
        with Session(get_engine()) as db:
            current = db.get(Repository, repo.id)
            if current is None or jobsvc.find_active(db, repo.id or 0, "sync") is not None:
                return
            queued = jobsvc.enqueue(
                db,
                current,
                params={"after_integrity_failure": job.id},
                requested_by="worker",
            )
    except Exception:
        log.exception("could not queue a sync after the integrity failure")
        return
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(f"# sync {queued.id} queued: its check quarantines the files\n")


def _index_retry(
    claimed: ClaimedJob, worker_id: str, repo: Repository, summary: str, log_path: Path
) -> None:
    """Sync again, if allowed, after a sync left a tree that does not satisfy its indices.

    Retries while the repository's retry policy has attempts left (whatever its
    retryable exit codes), then fails; no export is chained.
    """
    policy = dict(repo.retry_policy)
    retry = retry_policy.attempts_left(policy, claimed.attempt)
    delay = retry_policy.backoff_seconds(policy, claimed.attempt) if retry else None
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write(
            "# index or signature check failed; "
            + (f"syncing again in {delay} s\n" if retry else "no attempts left\n")
        )
    log.warning(
        "sync left an inconsistent tree",
        extra={"job_id": claimed.id, "retry": retry},
    )
    finish(
        claimed.id,
        worker_id,
        status="queued" if retry else "failed",
        exit_code=None,
        summary=summary,
        retry_delay=delay,
    )


def _build_sync_plan(
    job: Job,
    repo: Repository,
    settings: Settings,
) -> tuple[
    builders.BuildPlan,
    DebmirrorAdapter | FtpsyncAdapter | RsyncAdapter | WgetAdapter,
    DebmirrorPlan | FtpsyncPlan | RsyncPlan | WgetPlan,
    datetime,
]:
    """Build an adapter-based plan for a supported sync method."""
    if job.type != "sync":
        raise ExportError("only sync jobs use a sync adapter")

    if repo.tool not in (Tool.FTPSYNC, Tool.RSYNC, Tool.DEBMIRROR, Tool.WGET):
        raise ExportError(f"no sync adapter registered for {repo.tool}")

    sync_plan = build_sync_plan(job, repo, settings)
    if isinstance(sync_plan, FtpsyncPlan):
        adapter: DebmirrorAdapter | FtpsyncAdapter | RsyncAdapter | WgetAdapter = FtpsyncAdapter()
    elif isinstance(sync_plan, RsyncPlan):
        adapter = RsyncAdapter()
    elif isinstance(sync_plan, DebmirrorPlan):
        adapter = DebmirrorAdapter()
    elif isinstance(sync_plan, WgetPlan):
        adapter = WgetAdapter()
    else:
        raise ExportError("sync plan factory returned an unexpected plan type")

    adapter.validate_plan(sync_plan)

    context = SyncExecutionContext(
        settings=settings,
        job=job,
        repository=repo,
        target=sync_plan.target,
        work_dir=sync_plan.work_dir,
        log_dir=sync_plan.log_dir,
    )

    return (
        adapter.build_plan(sync_plan, context),
        adapter,
        sync_plan,
        job.started_at or utcnow(),
    )


def _rehash(
    claimed: ClaimedJob,
    worker_id: str,
    repo: Repository,
    settings: Settings,
    lease: Lease,
    log_path: Path,
) -> None:
    """Re-read every file of the repository and rebuild its hash cache.

    Files whose content changed without a stat change fail the job without a retry
    (re-reading gives the same answer); every such path is written to the job log.
    """
    with log_path.open("a", encoding="utf-8") as handle:
        handle.write("# rehash: reading every file, rebuilding the hash cache\n")
        logged = -10.0

        def pulse(pct: float | None, text: str) -> None:
            nonlocal logged
            lease.update(pct, text)
            if lease.cancelled():
                raise ExportCancelled("rehash cancelled")
            if pct is not None and pct >= logged + 10:
                logged = pct
                handle.write(f"# {pct:.0f}% {text}\n")
                handle.flush()

        result = rehash.repository(repo.slug, settings, pulse)
        handle.write(f"# {result.summary()}\n")
        for path in result.mismatched:
            handle.write(f"# content changed without a stat change: {path}\n")

    if result.mismatched:
        log.warning(
            "rehash found changed content",
            extra={"job_id": claimed.id, "repo": repo.slug, "count": len(result.mismatched)},
        )
        finish(
            claimed.id,
            worker_id,
            status="failed",
            exit_code=1,
            summary=(
                f"{len(result.mismatched)} files changed content without a stat change "
                f"(possible disk corruption), e.g. {result.mismatched[0]}; see the job log"
            ),
        )
        return
    finish(claimed.id, worker_id, status="succeeded", exit_code=0)


def _execute(
    claimed: ClaimedJob,
    worker_id: str,
    settings: Settings,
    stopping: threading.Event,
) -> None:
    job, repo = _load(claimed)
    log_path = logs.job_log_path(claimed.id, settings)

    with immediate_session() as db:
        current = db.get(Job, claimed.id)
        if current is None or current.claimed_by != worker_id:
            raise LeaseLost("job ownership was lost")
        # log_path is set on the first run and kept for retries and deferrals, which
        # append to the same file. A file that exists before the first run belongs to
        # an earlier job with the same id.
        first_run = not current.log_path
        current.log_path = str(log_path)
        db.add(current)
        audit.record(
            db,
            actor="worker",
            action="job.start",
            target_type="job",
            target_id=str(claimed.id),
            detail={"repo": repo.slug, "type": job.type, "attempt": job.attempt},
            commit=False,
        )

    if first_run:
        logs.quarantine_stale(log_path)

    with repository_guard(settings, claimed.repo_id) as acquired:
        if not acquired:
            finish(
                claimed.id,
                worker_id,
                status="queued",
                exit_code=None,
                summary="waiting for previous process to release repository guard",
                retry_delay=10,
                defer=True,
            )
            return

        with Lease(claimed.id, worker_id, settings, stopping) as lease:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    logs.run_header(
                        claimed.id,
                        job.attempt,
                        repo.slug,
                        job.type,
                        job.tool,
                        worker_id,
                        utcnow(),
                    )
                )
            try:
                if job.type == "rehash":
                    _rehash(claimed, worker_id, repo, settings, lease, log_path)
                    return

                if job.type == "export":
                    with log_path.open("a", encoding="utf-8") as handle:
                        handle.write(f"# export attempt {job.attempt}\n")
                        recovered = export_jobs.published_for_job(job.id or 0, settings)
                        if recovered:
                            export_id = recovered
                            handle.write(f"# recovered published export {export_id}\n")
                        else:

                            def pulse(pct: float | None, text: str) -> None:
                                lease.export_pulse(pct, text)
                                if pct is not None:
                                    handle.write(f"# {pct:.0f}% {text}\n")
                                    handle.flush()

                            export_id = export_engine.execute(
                                job, repo, settings, pulse, _log_writer(handle)
                            )
                            handle.write(f"# published {export_id}\n")

                    finish(
                        claimed.id,
                        worker_id,
                        status="succeeded",
                        exit_code=0,
                    )
                    with contextlib.suppress(OSError):
                        export_jobs.discard_sync_inventory(
                            settings, job.params.get("sync_snapshot")
                        )
                    return

                plan, adapter, sync_plan, started_at = _build_sync_plan(job, repo, settings)

                environment = dict(os.environ)
                environment["GNUPGHOME"] = str(settings.gnupg_dir)
                environment["LC_ALL"] = "C"

                result = Runner(
                    plan,
                    log_path,
                    tick=lease.update,
                    is_cancelled=lease.cancelled,
                    env=environment,
                ).run()

                if lease.lost.is_set():
                    raise LeaseLost("job ownership was lost")

                sync_result = adapter.interpret_result(
                    sync_plan,
                    result,
                    started_at,
                    utcnow(),
                )

                if result.cancelled:
                    finish(
                        claimed.id,
                        worker_id,
                        status="cancelled",
                        exit_code=result.exit_code,
                        summary="cancelled by operator or worker shutdown",
                    )
                    return

                if result.exit_code:
                    summary = (
                        sync_result.message
                        if sync_result is not None and sync_result.message
                        else f"tool exited {result.exit_code}"
                    )
                    _failed(
                        claimed,
                        worker_id,
                        repo,
                        result.exit_code,
                        summary,
                    )
                    return

                if sync_result is not None and sync_result.status not in {
                    SyncStatus.SUCCEEDED,
                    SyncStatus.SUCCEEDED_WITH_WARNINGS,
                }:
                    _failed(
                        claimed,
                        worker_id,
                        repo,
                        result.exit_code or 1,
                        sync_result.message or "sync adapter reported failure",
                    )
                    return

                # The sync inventory exists only to pin the state a chained export must
                # publish; without a chained export nothing would ever read it.
                snapshot_path: Path | None = None
                should_chain = bool(job.params.get("chain_export", repo.chain_export))
                if should_chain and not job.dry_run:
                    snapshot_path = export_engine.capture_sync(
                        settings,
                        repo,
                        job,
                        lease.export_pulse,
                    )

                summary = ""
                if not job.dry_run:
                    try:
                        summary = _sync_index_check(
                            job, repo, settings, lease, log_path, snapshot_path
                        )
                    except export_engine.IndexCheckFailed as exc:
                        if snapshot_path is not None:
                            with contextlib.suppress(OSError):
                                snapshot_path.unlink()
                        incident = _quarantine(job, repo, settings, exc, log_path)
                        if incident is not None and incident.repeated:
                            _quarantine_repeated(claimed, worker_id, incident, log_path)
                            return
                        _index_retry(claimed, worker_id, repo, str(exc), log_path)
                        return

                finish(
                    claimed.id,
                    worker_id,
                    status="succeeded",
                    exit_code=0,
                    summary=summary,
                    chain_snapshot=snapshot_path,
                )
            except ExportCancelled:
                if job.type == "rehash":
                    note, what = "rehash cancelled", "rehash cancelled"
                else:
                    note, what = (
                        "export cancelled before publication",
                        "cancelled before publication",
                    )
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(f"# {note}\n")
                finish(
                    claimed.id,
                    worker_id,
                    status="cancelled",
                    exit_code=None,
                    summary=what,
                )
            except export_engine.IndexCheckFailed as exc:
                # The tree does not satisfy its own indices. Retrying the export cannot
                # help: sync again, or export anyway (job detail page).
                with log_path.open("a", encoding="utf-8") as handle:
                    export_engine.write_findings(_log_writer(handle), exc.report)
                    reason = (
                        "upstream signature check (integrity)"
                        if exc.integrity
                        else "index or signature check (mode block)"
                    )
                    handle.write(f"# export refused: {reason}\n")
                log.warning(
                    "export refused by the index check",
                    extra={"job_id": claimed.id, "findings": len(exc.report.findings)},
                )
                finish(
                    claimed.id,
                    worker_id,
                    status="failed",
                    exit_code=None,
                    summary=str(exc),
                )
                if job.type == "export":
                    _sync_after_integrity_failure(job, repo, exc, log_path)
            except (SyncConfigurationError, builders.BuildError) as exc:
                # The repository configuration cannot produce a runnable plan. Retrying
                # cannot help, and the operator needs the reason, not a generic message.
                message = "configuration error: " + " ".join(str(exc).split())
                log.warning(
                    "job configuration invalid",
                    extra={"job_id": claimed.id, "error": message},
                )
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write(f"# {message}\n")
                finish(
                    claimed.id,
                    worker_id,
                    status="failed",
                    exit_code=None,
                    summary=message,
                )
            except LeaseLost:
                raise
            except Exception:
                log.exception("job execution failed", extra={"job_id": claimed.id})
                with log_path.open("a", encoding="utf-8") as handle:
                    handle.write("# execution failed; inspect worker diagnostics\n")
                _failed(
                    claimed,
                    worker_id,
                    repo,
                    1,
                    "execution failed; inspect worker diagnostics",
                )


def _health_loop(stop: threading.Event) -> None:
    while not stop.is_set():
        WORKER_ALIVE_FILE.touch()
        stop.wait(5)


def _parse_tools(value: str) -> tuple[Tool, ...]:
    try:
        tools = tuple(Tool(name.strip()) for name in value.split(",") if name.strip())
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"unsupported tool: {exc}") from exc

    if not tools:
        raise argparse.ArgumentTypeError("at least one tool is required")
    return tools


def main() -> int:
    """Run the worker loop (``mirrorhub-worker``) until stopped; return the exit code."""
    parser = argparse.ArgumentParser(prog="mirrorhub-worker")
    parser.add_argument(
        "--tool",
        choices=TOOLS,
        help="Run a single-tool worker (deprecated; use --tools instead).",
    )
    parser.add_argument(
        "--tools",
        type=_parse_tools,
        default="ftpsync,rsync,debmirror,wget",
        help="Comma-separated sync tools handled by this worker.",
    )
    arguments = parser.parse_args()

    tools = (Tool(arguments.tool),) if arguments.tool else arguments.tools
    worker_concurrency = int(os.getenv("MIRRORHUB_WORKER_CONCURRENCY", "1"))

    settings = get_settings()
    settings.ensure_dirs()
    configure_logging(settings.log_format, settings.log_level)
    stopping = threading.Event()
    health_stop = threading.Event()

    def handle_signal(_signum: int, _frame: FrameType | None) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    wait_for_schema()
    health = threading.Thread(
        target=_health_loop,
        args=(health_stop,),
        daemon=True,
    )
    health.start()
    capabilities = "-".join(sorted(tool.value for tool in tools))
    worker_id = f"{socket.gethostname()}:{os.getpid()}:{capabilities}:{secrets.token_hex(3)}"

    try:
        while not stopping.is_set():
            claim.recover_stale(stale_after_s=settings.heartbeat_stale_s)
            claimed = claim.claim_next(
                worker_id=worker_id,
                tools=tools,
                limit=worker_concurrency,
                global_limit=settings.global_concurrency,
            )
            if claimed is None:
                stopping.wait(POLL_SECONDS)
                continue
            try:
                _execute(claimed, worker_id, settings, stopping)
            except LeaseLost:
                log.warning(
                    "job lease lost; old worker stopped execution",
                    extra={"job_id": claimed.id},
                )
            except Exception:
                log.exception(
                    "worker operation failed",
                    extra={"job_id": claimed.id},
                )
                finish(
                    claimed.id,
                    worker_id,
                    status="failed",
                    exit_code=None,
                    summary="worker operation failed",
                )
    finally:
        health_stop.set()
        health.join(timeout=6)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
