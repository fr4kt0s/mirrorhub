"""Uploader state: process lock and markers of what was uploaded.

<state_dir>/uploader.lock
<state_dir>/exports/<slug>/<export-id>.json   one per uploaded export
<state_dir>/events/<name>                     one per uploaded event file
<state_dir>/quarantine/<slug>/<incident>      digest of the report.json uploaded last
"""

from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from mirrorhub.uploader.errors import LockError


class State:
    """Markers and lock below state_dir."""

    def __init__(self, state_dir: Path) -> None:
        self.root = state_dir

    @contextmanager
    def locked(self) -> Iterator[None]:
        """Hold the uploader lock (flock); LockError if another uploader runs."""
        self.root.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(self.root / "uploader.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise LockError("another uploader is running (uploader.lock is held)") from exc
            yield
        finally:
            os.close(descriptor)

    def _export_marker(self, slug: str, export_id: str) -> Path:
        return self.root / "exports" / slug / f"{export_id}.json"

    def export_uploaded(self, slug: str, export_id: str) -> bool:
        """Return True if the export was uploaded completely before."""
        return self._export_marker(slug, export_id).is_file()

    def mark_export(self, slug: str, export_id: str, record: dict[str, Any]) -> None:
        """Record a completely uploaded export (atomic write)."""
        _write(self._export_marker(slug, export_id), json.dumps(record, indent=2) + "\n")

    def mark_archived(self, slug: str, export_id: str, path: Path, archived_at: str) -> None:
        """Add where and when the export was moved to its upload record."""
        marker = self._export_marker(slug, export_id)
        try:
            record = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            record = {"slug": slug, "export_id": export_id}
        record.update(archived_at=archived_at, archive_path=str(path))
        _write(marker, json.dumps(record, indent=2) + "\n")

    def archived_at(self, slug: str, export_id: str) -> float | None:
        """When the export was moved to the archive (epoch seconds), if recorded."""
        try:
            record = json.loads(self._export_marker(slug, export_id).read_text(encoding="utf-8"))
            return datetime.fromisoformat(str(record["archived_at"])).timestamp()
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def uploaded_exports(self) -> list[dict[str, Any]]:
        """All export records, oldest upload first."""
        records = []
        for path in sorted((self.root / "exports").glob("*/*.json")):
            try:
                records.append(json.loads(path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                continue
        return sorted(records, key=lambda record: str(record.get("uploaded_at", "")))

    def quarantine_uploaded(self, slug: str, incident: str) -> str:
        """Return the report digest of the incident's last upload ("" if never)."""
        try:
            marker = self.root / "quarantine" / slug / incident
            return marker.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def mark_quarantine(self, slug: str, incident: str, report_digest: str) -> None:
        """Record an uploaded incident (uploaded again when its report changes)."""
        _write(self.root / "quarantine" / slug / incident, report_digest + "\n")

    def event_uploaded(self, name: str) -> bool:
        """Return True if the event file was uploaded before."""
        return (self.root / "events" / name).is_file()

    def mark_event(self, name: str, uploaded_at: str) -> None:
        """Record an uploaded event file."""
        _write(self.root / "events" / name, uploaded_at + "\n")

    def prune_events(self, present: set[str]) -> None:
        """Forget event markers whose file is gone from the drop folder."""
        directory = self.root / "events"
        if not directory.is_dir():
            return
        for marker in directory.iterdir():
            if marker.name not in present and not marker.name.startswith("."):
                marker.unlink(missing_ok=True)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    with temporary.open("w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(temporary, path)
