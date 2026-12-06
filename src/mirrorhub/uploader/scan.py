"""Find uploadable exports and event files, and make sure nobody is still writing them.

Safety layers, all of which must pass before a file is uploaded:

1. Contract: only ``<slug>/<export-id>/`` directories with ``.done`` (written last by the
   exporter); ``*.tmp`` directories, hidden temporary files and other ``_`` directories
   are ignored.
2. Quiet period: mtime and ctime of every file *and* of the directory are older than
   ``settle_seconds`` (a new file in the directory changes the directory's mtime).
3. Open writers: no process on this host holds the file open for writing
   (``/proc/<pid>/fdinfo``; best effort, needs permission to see the writer).
4. Snapshot: inode, size, mtime and ctime are recorded before the upload and compared
   with the open file before and after it (see upload.py); any change discards the
   upload.
"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from mirrorhub.uploader.errors import NotReady

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
EXPORT_ID_RE = re.compile(r"^\d{8}T\d{6}Z-(full|incr)$")
DONE = ".done"
EVENTS_DIRNAME = "_events"
QUARANTINE_DIRNAME = "_quarantine"
# Files of a quarantine incident that are uploaded, in this order (.done last).
QUARANTINE_FILES = ("files.tar", "report.json", "report.json.sha256")
EVENT_SUFFIXES = (".json", ".log")  # what the file channel writes (README)
_NAME_RE = re.compile(r"^[A-Za-z0-9._+-][A-Za-z0-9._+@=-]*$")


def safe_name(name: str) -> bool:
    """Plain file name: no path separators, control characters or spaces (FTP-safe)."""
    return bool(_NAME_RE.fullmatch(name)) and name not in (".", "..")


@dataclass(frozen=True)
class Snapshot:
    """Identity and state of a regular file at one moment."""

    dev: int
    ino: int
    size: int
    mtime_ns: int
    ctime_ns: int

    @classmethod
    def of(cls, result: os.stat_result) -> Snapshot:
        """Snapshot from a stat result."""
        return cls(
            result.st_dev, result.st_ino, result.st_size, result.st_mtime_ns, result.st_ctime_ns
        )

    @property
    def changed_ns(self) -> int:
        """Latest of mtime and ctime (ctime also moves on rename, chmod and truncation)."""
        return max(self.mtime_ns, self.ctime_ns)


def take_snapshot(path: Path) -> Snapshot:
    """Snapshot of a regular file (NotReady for symlinks, directories or missing files)."""
    try:
        result = os.lstat(path)
    except FileNotFoundError as exc:
        raise NotReady(f"{path.name} disappeared") from exc
    if not stat.S_ISREG(result.st_mode):
        raise NotReady(f"{path.name} is not a regular file")
    return Snapshot.of(result)


def check_quiet(path: Path, changed_ns: int, settle_seconds: float, now: float) -> None:
    """NotReady if path changed less than settle_seconds ago."""
    age = now - changed_ns / 1e9
    if age < settle_seconds:
        raise NotReady(
            f"{path.name} changed {max(age, 0):.0f}s ago (waiting for {settle_seconds:g}s quiet)"
        )


def open_writers(wanted: Iterable[Snapshot]) -> dict[tuple[int, int], int]:
    """Map (dev, inode) of the wanted files to the pid of a process writing them.

    Reads /proc/<pid>/fd and fdinfo. Processes the uploader may not inspect (other
    users without root, other hosts on NFS) stay invisible: this check complements the
    quiet period, it does not replace it.
    """
    keys = {(snapshot.dev, snapshot.ino) for snapshot in wanted}
    found: dict[tuple[int, int], int] = {}
    if not keys:
        return found
    own = os.getpid()
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for entry in entries:
        if not entry.isdigit() or int(entry) == own:
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            descriptors = os.listdir(fd_dir)
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                result = os.stat(f"{fd_dir}/{descriptor}")
            except OSError:
                continue
            key = (result.st_dev, result.st_ino)
            if key not in keys or key in found:
                continue
            if _writable(f"/proc/{entry}/fdinfo/{descriptor}"):
                found[key] = int(entry)
    return found


def _writable(fdinfo: str) -> bool:
    try:
        with open(fdinfo, encoding="ascii") as handle:
            for line in handle:
                if line.startswith("flags:"):
                    flags = int(line.split()[1], 8)
                    return flags & os.O_ACCMODE != os.O_RDONLY
    except (OSError, ValueError, IndexError):
        return False
    return False


def check_writers(snapshots: dict[Path, Snapshot], enabled: bool) -> None:
    """NotReady if a process on this host has one of the files open for writing."""
    if not enabled:
        return
    writers = open_writers(snapshots.values())
    for path, snapshot in snapshots.items():
        pid = writers.get((snapshot.dev, snapshot.ino))
        if pid is not None:
            raise NotReady(f"{path.name} is open for writing by pid {pid}")


@dataclass(frozen=True)
class ExportDir:
    """A published export in the drop folder."""

    slug: str
    export_id: str
    path: Path

    @property
    def remote(self) -> str:
        """Relative directory on the target: <slug>/<export-id>."""
        return f"{self.slug}/{self.export_id}"


def find_exports(source_dir: Path, slugs: tuple[str, ...] = ()) -> list[ExportDir]:
    """Return published exports (directories with .done), by slug, oldest first.

    Export ids start with a UTC timestamp, so sorting them gives the publication order:
    a full export is always uploaded before incremental exports built on it.
    """
    exports: list[ExportDir] = []
    if not source_dir.is_dir():
        return exports
    for slug_dir in sorted(source_dir.iterdir()):
        slug = slug_dir.name
        if not SLUG_RE.fullmatch(slug) or slug_dir.is_symlink() or not slug_dir.is_dir():
            continue  # _events, *.tmp, stray files
        if slugs and slug not in slugs:
            continue
        for child in sorted(slug_dir.iterdir()):
            if (
                EXPORT_ID_RE.fullmatch(child.name)
                and not child.is_symlink()
                and child.is_dir()
                and (child / DONE).is_file()
            ):
                exports.append(ExportDir(slug, child.name, child))
    return exports


def export_files(directory: Path) -> list[Path]:
    """All files of an export, .done last; NotReady on anything unexpected."""
    files: list[Path] = []
    for child in sorted(directory.iterdir()):
        if child.name != DONE and child.name.startswith("."):
            raise NotReady(f"unexpected hidden file {child.name!r} in {directory.name}")
        if not safe_name(child.name):
            raise NotReady(f"unsafe file name {child.name!r} in {directory.name}")
        if child.is_symlink() or not child.is_file():
            raise NotReady(f"{child.name} in {directory.name} is not a regular file")
        if child.name != DONE:
            files.append(child)
    return [*files, directory / DONE]


def check_export_ready(
    export: ExportDir, settle_seconds: float, now: float, check_open: bool
) -> dict[Path, Snapshot]:
    """Snapshots of every file of a quiet, complete export (NotReady otherwise)."""
    files = export_files(export.path)
    directory = os.stat(export.path)
    check_quiet(export.path, max(directory.st_mtime_ns, directory.st_ctime_ns), settle_seconds, now)
    snapshots = {path: take_snapshot(path) for path in files}
    for path, snapshot in snapshots.items():
        check_quiet(path, snapshot.changed_ns, settle_seconds, now)
    check_writers(snapshots, check_open)
    return snapshots


def find_events(source_dir: Path) -> list[Path]:
    """Event files (*.json, *.log) in <source_dir>/_events, oldest first, .json after .log.

    The sender writes them as hidden temporary files and renames them; hidden and
    other files are therefore skipped.
    """
    directory = source_dir / EVENTS_DIRNAME
    if directory.is_symlink() or not directory.is_dir():
        return []
    found: list[tuple[int, bool, str, Path]] = []
    for child in directory.iterdir():
        if (
            child.name.startswith(".")
            or child.suffix not in EVENT_SUFFIXES
            or not safe_name(child.name)
        ):
            continue
        try:
            result = os.lstat(child)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(result.st_mode):
            stem = child.name.rsplit(".", 1)[0]
            found.append((result.st_mtime_ns, child.suffix == ".json", stem, child))
    # The .log of an event is copied before its .json; keep that order on the target.
    found.sort(key=lambda item: (item[2], item[1]))
    found.sort(key=lambda item: item[0])
    return [item[3] for item in found]
