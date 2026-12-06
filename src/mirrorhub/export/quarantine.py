"""Quarantine for files that fail the integrity check (sender, sync worker).

A file an index of the repository names with another size or SHA-256, or a Release
file with a bad signature or replaced after the check, may have been tampered with.
It must neither stay in the mirror nor be exported. The sync worker moves it into an
incident below ``MIRRORHUB_QUARANTINE_DIR`` and syncs again; since the file is gone,
every tool fetches it again (rsync and ftpsync only compare size and mtime).

    <quarantine>/<slug>/<UTC>-job<id>/
        files.tar           the files, as attempt<n>/<relative path>; never unpacked here
        report.json         per file: path, attempt, finding, size and SHA-256 found
        report.json.sha256
        state.json          open / investigated (web UI), written apart from the report
        .done               written last, once

If the same path fails again in a later attempt of the same job, the upstream serves
it that way: the job fails instead of retrying (``Incident.repeated``). Limits: above
``quarantine_max_incident_mb`` / ``quarantine_max_total_mb`` a file is still removed
from the mirror, but only its report entry is kept (``stored: false``) — evidence is
never deleted to make room. Incidents are removed only after they were marked
investigated and ``quarantine_keep_days`` passed (``purge``).

The export worker mounts the mirror read-only: an integrity finding there refuses the
export and queues a sync, whose check then quarantines the file.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tarfile
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from mirrorhub.indexcheck.common import Finding, Inventory, resolve

# Finding kinds whose path is moved into quarantine.
QUARANTINE_KINDS = frozenset({"sha256", "size", "signature", "changed"})
REPORT = "report.json"
ARCHIVE = "files.tar"
STATE = "state.json"
DONE = ".done"
CHUNK = 1024 * 1024


@dataclass
class Incident:
    """Result of quarantining the files of one attempt."""

    slug: str
    incident_id: str
    directory: Path
    files: list[dict[str, Any]] = field(default_factory=list)  # entries of this attempt
    repeated: list[str] = field(default_factory=list)  # paths that failed in an earlier attempt

    @property
    def stored_bytes(self) -> int:
        """Bytes of this attempt's files kept in files.tar."""
        return sum(int(entry["size"]) for entry in self.files if entry["stored"])

    def summary(self) -> str:
        """One line for job logs and summaries."""
        kept = sum(1 for entry in self.files if entry["stored"])
        text = (
            f"{len(self.files)} file(s) quarantined in {self.incident_id}"
            f" ({kept} stored, {self.stored_bytes} bytes)"
        )
        if kept < len(self.files):
            text += "; quarantine limit reached: only the report kept for the others"
        return text


def candidates(findings: Iterable[Finding], inventory: Inventory) -> dict[str, Finding]:
    """Map each regular file to quarantine to the finding that names it.

    Paths are resolved through the inventory's symlinks; a Release file's
    ``Release.gpg`` goes with it.
    """
    chosen: dict[str, Finding] = {}
    for finding in findings:
        if finding.kind not in QUARANTINE_KINDS:
            continue
        resolved = resolve(inventory, finding.path)
        if resolved is None or inventory[resolved].get("type") != "file":
            continue
        chosen.setdefault(resolved, finding)
        if resolved.rsplit("/", 1)[-1] == "Release":
            detached = resolved + ".gpg"
            if inventory.get(detached, {}).get("type") == "file":
                chosen.setdefault(detached, finding)
    return dict(sorted(chosen.items()))


def _incident_dir(quarantine_dir: Path, slug: str, job_id: int, now: datetime) -> Path:
    """Return the incident directory of this job (all attempts share it), created if needed."""
    parent = quarantine_dir / slug
    existing = sorted(parent.glob(f"*-job{job_id}")) if parent.is_dir() else []
    if existing:
        return existing[0]
    directory = parent / f"{now.strftime('%Y%m%dT%H%M%SZ')}-job{job_id}"
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def _load_report(directory: Path) -> dict[str, Any]:
    try:
        value = json.loads((directory / REPORT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _write_atomic(path: Path, data: bytes) -> None:
    handle, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        Path(temporary).replace(path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def stored_total(quarantine_dir: Path) -> int:
    """Return the bytes of every files.tar below the quarantine directory."""
    if not quarantine_dir.is_dir():
        return 0
    total = 0
    for archive in quarantine_dir.glob(f"*/*/{ARCHIVE}"):
        try:
            total += archive.stat().st_size
        except OSError:
            continue
    return total


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def isolate(
    quarantine_dir: Path,
    slug: str,
    job_id: int,
    attempt: int,
    root: Path,
    files: dict[str, Finding],
    *,
    context: dict[str, Any],
    max_incident_bytes: int,
    max_total_bytes: int,
    now: datetime | None = None,
) -> Incident | None:
    """Move the files out of the repository tree into this job's incident.

    ``files``: relative path → finding (see candidates). ``context`` goes into the
    report (upstream, tool, …). Returns None if there was nothing to move.
    """
    if not files:
        return None
    now = now or datetime.now(UTC)
    directory = _incident_dir(quarantine_dir, slug, job_id, now)
    report = _load_report(directory)
    earlier = {str(entry.get("path")) for entry in report.get("files", [])}
    incident = Incident(slug, directory.name, directory)
    incident.repeated = sorted(path for path in files if path in earlier)

    archive_bytes = (directory / ARCHIVE).stat().st_size if (directory / ARCHIVE).exists() else 0
    total = stored_total(quarantine_dir)
    with tarfile.open(directory / ARCHIVE, "a", format=tarfile.PAX_FORMAT) as tar:
        for relative, finding in files.items():
            source = root / relative
            try:
                info = source.lstat()
            except FileNotFoundError:
                continue
            size = info.st_size
            fits = archive_bytes + size <= max_incident_bytes and total + size <= max_total_bytes
            entry: dict[str, Any] = {
                "path": relative,
                "attempt": attempt,
                "kind": finding.kind,
                "source": finding.source,
                "detail": finding.detail,
                "size": size,
                "sha256": _digest(source),
                "stored": fits,
                "time": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }
            if fits:
                tar.add(source, arcname=f"attempt{attempt}/{relative}", recursive=False)
                archive_bytes += size
                total += size
            incident.files.append(entry)
    with (directory / ARCHIVE).open("rb+") as stream:
        os.fsync(stream.fileno())
    # Only after the archive is on disk: take the files out of the mirror.
    for entry in incident.files:
        (root / entry["path"]).unlink(missing_ok=True)

    report.setdefault("version", 1)
    report.setdefault("slug", slug)
    report.setdefault("incident", directory.name)
    report.setdefault("job_id", job_id)
    report.setdefault("created", now.strftime("%Y-%m-%dT%H:%M:%SZ"))
    report.update(context)
    report["files"] = [*report.get("files", []), *incident.files]
    data = (json.dumps(report, indent=1, sort_keys=True) + "\n").encode()
    _write_atomic(directory / REPORT, data)
    _write_atomic(
        directory / (REPORT + ".sha256"),
        f"{hashlib.sha256(data).hexdigest()}  {REPORT}\n".encode(),
    )
    if not (directory / STATE).exists():
        _write_atomic(directory / STATE, b'{"state": "open"}\n')
    if not (directory / DONE).exists():
        _write_atomic(directory / DONE, b"")
    return incident


# --- incidents for the web UI and retention ---------------------------------------


@dataclass(frozen=True)
class IncidentInfo:
    """An incident as the web UI lists it."""

    slug: str
    incident_id: str
    directory: Path
    created: str
    job_id: int | None
    files: list[dict[str, Any]]
    state: dict[str, Any]
    archive_bytes: int

    @property
    def open(self) -> bool:
        """True until the incident was marked investigated."""
        return self.state.get("state") != "investigated"


def _safe_name(value: str) -> bool:
    return bool(value) and "/" not in value and value not in (".", "..") and "\x00" not in value


def load(quarantine_dir: Path, slug: str, incident_id: str) -> IncidentInfo | None:
    """Read one incident (None if it does not exist or the names are not plain)."""
    if not (_safe_name(slug) and _safe_name(incident_id)):
        return None
    directory = quarantine_dir / slug / incident_id
    if not (directory / DONE).exists():
        return None
    report = _load_report(directory)
    try:
        state = json.loads((directory / STATE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {"state": "open"}
    archive = directory / ARCHIVE
    job_id = report.get("job_id")
    return IncidentInfo(
        slug=slug,
        incident_id=incident_id,
        directory=directory,
        created=str(report.get("created") or ""),
        job_id=job_id if isinstance(job_id, int) else None,
        files=[entry for entry in report.get("files", []) if isinstance(entry, dict)],
        state=state if isinstance(state, dict) else {"state": "open"},
        archive_bytes=archive.stat().st_size if archive.exists() else 0,
    )


def list_incidents(quarantine_dir: Path) -> list[IncidentInfo]:
    """Return every complete incident, newest first."""
    if not quarantine_dir.is_dir():
        return []
    found: list[IncidentInfo] = []
    for done in quarantine_dir.glob(f"*/*/{DONE}"):
        info = load(quarantine_dir, done.parent.parent.name, done.parent.name)
        if info is not None:
            found.append(info)
    return sorted(found, key=lambda info: (info.created, info.incident_id), reverse=True)


def mark_investigated(info: IncidentInfo, *, actor: str, note: str, now: datetime) -> None:
    """Record that the operator investigated the incident (state.json, not the report)."""
    state = {
        "state": "investigated",
        "by": actor,
        "at": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "note": note[:2000],
    }
    _write_atomic(info.directory / STATE, (json.dumps(state, indent=1) + "\n").encode())


def purge(quarantine_dir: Path, keep_days: int, now: datetime) -> list[str]:
    """Remove incidents investigated more than keep_days ago; return their ids."""
    removed: list[str] = []
    limit = now - timedelta(days=keep_days)
    for info in list_incidents(quarantine_dir):
        if info.open:
            continue
        try:
            when = datetime.fromisoformat(str(info.state.get("at", "")).replace("Z", "+00:00"))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        if when < limit:
            shutil.rmtree(info.directory, ignore_errors=True)
            removed.append(f"{info.slug}/{info.incident_id}")
    return removed
