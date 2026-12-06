"""One upload pass: event files first, then published exports in order.

Files are copied to the target as they are, under their own names (no temporary
names, no rename). An export's ``.done`` goes last, after all other files were
uploaded and checked, so a receiver that follows the export contract (ignore
directories without ``.done``) never takes an incomplete export. A failed or
aborted file is deleted on the target and later sent again completely.
"""

from __future__ import annotations

import contextlib
import logging
import os
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import BinaryIO

from mirrorhub.uploader import scan, targets
from mirrorhub.uploader.config import Config
from mirrorhub.uploader.errors import ChangedDuringUpload, NotReady, TargetError, UploaderError
from mirrorhub.uploader.state import State

log = logging.getLogger("mirrorhub.uploader")


@dataclass
class PassResult:
    """What one pass did."""

    exports: list[str] = field(default_factory=list)
    events: list[str] = field(default_factory=list)
    waiting: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    planned: list[str] = field(default_factory=list)
    purged: list[str] = field(default_factory=list)


class _Limited:
    """Reads at most `limit` bytes from a file and counts them."""

    def __init__(self, handle: BinaryIO, limit: int) -> None:
        self.handle = handle
        self.remaining = limit
        self.count = 0

    def read(self, size: int = -1, /) -> bytes:
        """Read up to size bytes, never past the limit."""
        if self.remaining <= 0:
            return b""
        wanted = self.remaining if size < 0 else min(size, self.remaining)
        data = self.handle.read(wanted)
        self.remaining -= len(data)
        self.count += len(data)
        return data


def _iso(moment: float | None = None) -> str:
    when = datetime.now(UTC) if moment is None else datetime.fromtimestamp(moment, UTC)
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


class Uploader:
    """Uploads exports and event files of one drop folder to one target."""

    def __init__(
        self,
        config: Config,
        *,
        dry_run: bool = False,
        clock: Callable[[], float] = time.time,
        should_stop: Callable[[], bool] = lambda: False,
        connect: Callable[[], targets.Client] | None = None,
    ) -> None:
        self.config = config
        self.state = State(config.state_dir)
        self.dry_run = dry_run
        self.clock = clock
        self.should_stop = should_stop
        self._connect = connect or (lambda: targets.connect(config.target))
        self._client: targets.Client | None = None
        self._last_events = 0.0
        self._size_unsupported = False
        self._result = PassResult()

    # -- connection ------------------------------------------------------------

    def _target(self) -> targets.Client:
        if self._client is None:
            self._client = self._connect()
            log.info("connected to %s", targets.describe(self.config.target))
        return self._client

    def _disconnect(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None

    # -- one file ----------------------------------------------------------------

    def _upload_file(self, path: Path, snapshot: scan.Snapshot, remote: str) -> None:
        """Copy one file under its own name, then check it; delete it on any failure."""
        client = self._target()
        with path.open("rb") as handle:
            if scan.Snapshot.of(os.fstat(handle.fileno())) != snapshot:
                raise ChangedDuringUpload(f"{path.name} changed before the upload started")
            reader = _Limited(handle, snapshot.size)
            try:
                client.put(reader, remote)
                after = scan.Snapshot.of(os.fstat(handle.fileno()))
                if after != snapshot or reader.count != snapshot.size:
                    raise ChangedDuringUpload(f"{path.name} changed during the upload")
                if scan.take_snapshot(path) != snapshot:
                    raise ChangedDuringUpload(f"{path.name} was replaced during the upload")
                self._check_size(remote, snapshot.size)
            except BaseException:
                # Never leave a partial file behind: the next pass sends it again completely.
                with contextlib.suppress(TargetError, OSError):
                    client.delete(remote)
                raise

    def _check_size(self, remote: str, expected: int) -> None:
        """Compare the stored size (FTP SIZE); skipped with a warning if unsupported."""
        if self._size_unsupported:
            return
        try:
            remote_size = self._target().size(remote)
        except targets.SizeUnsupported as exc:
            self._size_unsupported = True
            log.warning("target cannot report file sizes, upload sizes are not checked: %s", exc)
            return
        if remote_size != expected:
            raise TargetError(f"{remote}: target has {remote_size} bytes, expected {expected}")

    def _remote_exists(self, remote: str) -> bool:
        """Return True if the target reports the file; False if it cannot tell (no SIZE)."""
        if self._size_unsupported:
            return False
        try:
            return self._target().size(remote) is not None
        except targets.SizeUnsupported as exc:
            self._size_unsupported = True
            log.warning("target cannot report file sizes, upload sizes are not checked: %s", exc)
            return False

    # -- events --------------------------------------------------------------------

    def upload_events(self) -> None:
        """Upload every quiet, not yet uploaded event file (also between export files)."""
        self._last_events = self.clock()
        if not self.config.events:
            return
        files = scan.find_events(self.config.source_dir)
        keep = self.config.events_after_upload == "keep"
        if keep and not self.dry_run:
            self.state.prune_events({path.name for path in files})
        pending = [path for path in files if not (keep and self.state.event_uploaded(path.name))]
        for path in pending:
            if self.should_stop():
                return
            try:
                snapshot = scan.take_snapshot(path)
                scan.check_quiet(
                    path, snapshot.changed_ns, self.config.events_settle_seconds, self.clock()
                )
                scan.check_writers({path: snapshot}, self.config.check_open_files)
            except NotReady as exc:
                self._result.waiting.append(f"event {path.name}: {exc}")
                continue
            remote = f"{scan.EVENTS_DIRNAME}/{path.name}"
            if self.dry_run:
                self._result.planned.append(f"event {path.name}")
                continue
            try:
                self._target().ensure_dir(scan.EVENTS_DIRNAME)
                self._upload_file(path, snapshot, remote)
            except ChangedDuringUpload as exc:
                self._result.waiting.append(f"event {path.name}: {exc}")
                continue
            if keep:
                self.state.mark_event(path.name, _iso())
            else:
                path.unlink(missing_ok=True)
            self._result.events.append(path.name)
            log.info("uploaded event %s", path.name)

    def _maybe_events(self) -> None:
        """Keep events flowing while a long export is uploaded."""
        if self.clock() - self._last_events < self.config.poll_interval:
            return
        try:
            self.upload_events()
        except (UploaderError, OSError) as exc:
            self._result.failures.append(f"events: {exc}")
            log.error("event upload failed: %s", exc)

    # -- quarantine ----------------------------------------------------------------

    def upload_quarantine(self) -> None:
        """Upload quarantine incidents if enabled (quarantine = "files").

        An incident is complete once its ``.done`` exists; it is uploaded again when its
        report changes (a later attempt of the same sync added files). ``.done`` goes
        last. Nothing is deleted or moved on the sender.
        """
        if self.config.quarantine != "files":
            return
        root = self.config.quarantine_dir or self.config.source_dir / scan.QUARANTINE_DIRNAME
        if not root.is_dir():
            return
        for done in sorted(root.glob(f"*/*/{scan.DONE}")):
            if self.should_stop():
                return
            incident, slug = done.parent, done.parent.parent.name
            if self.config.slugs and slug not in self.config.slugs:
                continue
            try:
                digest = (incident / "report.json.sha256").read_text(encoding="utf-8").split()[0]
            except (OSError, IndexError):
                continue
            if self.state.quarantine_uploaded(slug, incident.name) == digest:
                continue
            remote_dir = f"{scan.QUARANTINE_DIRNAME}/{slug}/{incident.name}"
            if self.dry_run:
                self._result.planned.append(f"quarantine {slug}/{incident.name}")
                continue
            try:
                self._target().ensure_dir(remote_dir)
                for name in (*scan.QUARANTINE_FILES, scan.DONE):
                    path = incident / name
                    if not path.is_file():
                        continue
                    snapshot = scan.take_snapshot(path)
                    self._upload_file(path, snapshot, f"{remote_dir}/{name}")
            except (NotReady, ChangedDuringUpload) as exc:
                self._result.waiting.append(f"quarantine {slug}/{incident.name}: {exc}")
                continue
            self.state.mark_quarantine(slug, incident.name, digest)
            log.info("uploaded quarantine incident %s/%s", slug, incident.name)

    # -- exports -------------------------------------------------------------------

    def _after_upload(self, export: scan.ExportDir) -> None:
        action = self.config.after_upload
        if action == "keep" or not export.path.exists():
            return
        if action == "move":
            assert self.config.archive_dir is not None
            destination = self.config.archive_dir / export.slug / export.export_id
            if destination.exists():
                raise UploaderError(f"{destination} already exists; not moving {export.remote}")
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(export.path, destination)
            self.state.mark_archived(export.slug, export.export_id, destination, _iso(self.clock()))
            log.info("moved %s to %s", export.remote, destination)
            return
        # delete: .done first, so a half-deleted directory is never "published"
        (export.path / scan.DONE).unlink(missing_ok=True)
        for child in export.path.iterdir():
            child.unlink()
        export.path.rmdir()
        log.info("deleted %s from the drop folder", export.remote)

    def upload_export(self, export: scan.ExportDir) -> bool:
        """Upload one export; False if it is not ready yet. Raises on failures."""
        snapshots = scan.check_export_ready(
            export, self.config.settle_seconds, self.clock(), self.config.check_open_files
        )
        if self.config.verify:
            from mirrorhub.verify import VerificationError, verify

            try:
                verify(export.path)
            except (VerificationError, OSError, ValueError) as exc:
                raise UploaderError(f"{export.remote} failed verification: {exc}") from exc
            # Verification reads everything and takes time: nothing may have moved since.
            again = scan.check_export_ready(export, 0, self.clock(), False)
            if again != snapshots:
                raise NotReady(f"{export.remote} changed during verification")

        total = sum(snapshot.size for snapshot in snapshots.values())
        if self.dry_run:
            self._result.planned.append(f"export {export.remote} ({len(snapshots)} files)")
            return True

        client = self._target()
        done_remote = f"{export.remote}/{scan.DONE}"
        if self._remote_exists(done_remote):
            log.warning("%s is already complete on the target; recording it", export.remote)
        else:
            client.ensure_dir(export.remote)
            started = self.clock()
            for path, snapshot in snapshots.items():
                if self.should_stop():
                    raise UploaderError("stopped")
                if path.name == scan.DONE:
                    continue
                remote = f"{export.remote}/{path.name}"
                log.info("uploading %s (%d bytes)", remote, snapshot.size)
                self._upload_file(path, snapshot, remote)
                self._maybe_events()
            # Last look before publishing on the target: same files, all unchanged.
            final = scan.check_export_ready(export, 0, self.clock(), self.config.check_open_files)
            if final != snapshots:
                raise ChangedDuringUpload(f"{export.remote} changed during the upload")
            done = export.path / scan.DONE
            self._upload_file(done, snapshots[done], done_remote)
            elapsed = max(self.clock() - started, 0.001)
            log.info(
                "uploaded %s: %d files, %d bytes, %.1f MiB/s",
                export.remote,
                len(snapshots),
                total,
                total / elapsed / 1048576,
            )
        self.state.mark_export(
            export.slug,
            export.export_id,
            {
                "slug": export.slug,
                "export_id": export.export_id,
                "files": len(snapshots),
                "bytes": total,
                "target": targets.describe(self.config.target),
                "uploaded_at": _iso(),
            },
        )
        self._result.exports.append(export.remote)
        self._after_upload(export)
        return True

    def upload_exports(self) -> None:
        """Upload pending exports slug by slug, oldest first.

        A slug stops at its first export that is not ready or fails, so an incremental
        export never reaches the target before the export it builds on.
        """
        blocked: set[str] = set()
        for export in scan.find_exports(self.config.source_dir, self.config.slugs):
            if export.slug in blocked or self.should_stop():
                continue
            if self.state.export_uploaded(export.slug, export.export_id):
                if not self.dry_run:
                    try:
                        self._after_upload(export)
                    except OSError as exc:
                        self._result.failures.append(f"{export.remote}: {exc}")
                continue
            try:
                self.upload_export(export)
            except (NotReady, ChangedDuringUpload) as exc:
                blocked.add(export.slug)
                self._result.waiting.append(f"export {export.remote}: {exc}")
                log.debug("waiting for %s: %s", export.remote, exc)
            except (UploaderError, OSError) as exc:
                blocked.add(export.slug)
                self._result.failures.append(f"export {export.remote}: {exc}")
                log.error("upload of %s failed: %s", export.remote, exc)
                if isinstance(exc, TargetError):
                    self._disconnect_quietly()
            self._maybe_events()

    def _disconnect_quietly(self) -> None:
        try:
            self._disconnect()
        except (TargetError, OSError):
            self._client = None

    # -- archive ---------------------------------------------------------------------

    def purge_archive(self) -> None:
        """Delete archived exports older than archive_keep_days.

        The age counts from the move (recorded in the state); without a record, from
        the directory's ctime, which the move into the archive sets.
        """
        days = self.config.archive_keep_days
        root = self.config.archive_dir
        if days is None or root is None or root.is_symlink() or not root.is_dir():
            return
        limit = self.clock() - days * 86400
        for slug_dir in sorted(root.iterdir()):
            if not scan.SLUG_RE.fullmatch(slug_dir.name) or slug_dir.is_symlink():
                continue
            if not slug_dir.is_dir():
                continue
            for child in sorted(slug_dir.iterdir()):
                if not scan.EXPORT_ID_RE.fullmatch(child.name) or child.is_symlink():
                    continue
                if not child.is_dir():
                    continue
                archived = self.state.archived_at(slug_dir.name, child.name)
                if archived is None:
                    info = os.stat(child)
                    archived = max(info.st_mtime, info.st_ctime)
                if archived >= limit:
                    continue
                name = f"{slug_dir.name}/{child.name}"
                if self.dry_run:
                    self._result.planned.append(f"deletion of archived export {name}")
                    continue
                shutil.rmtree(child)
                self._result.purged.append(name)
                log.info("deleted archived export %s (older than %g days)", name, days)
            if not self.dry_run:
                with contextlib.suppress(OSError):
                    slug_dir.rmdir()  # only if empty

    # -- pass ----------------------------------------------------------------------

    def run_pass(self) -> PassResult:
        """Events, then exports; the connection is opened only when there is work."""
        self._result = PassResult()
        try:
            try:
                self.upload_events()
            except (UploaderError, OSError) as exc:
                self._result.failures.append(f"events: {exc}")
                log.error("event upload failed: %s", exc)
                self._disconnect_quietly()
            self.upload_exports()
            try:
                self.upload_quarantine()
            except (UploaderError, OSError) as exc:
                self._result.failures.append(f"quarantine: {exc}")
                log.error("quarantine upload failed: %s", exc)
        finally:
            self._disconnect_quietly()
        try:
            self.purge_archive()
        except OSError as exc:
            self._result.failures.append(f"archive: {exc}")
            log.error("archive cleanup failed: %s", exc)
        return self._result
