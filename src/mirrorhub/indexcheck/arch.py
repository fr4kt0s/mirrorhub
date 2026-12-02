"""Arch repositories: <repo>.db → package files next to it.

A repository database is a tar archive (gzip, xz, zstd, bzip2 or none) with one
``<name>-<version>/desc`` per package. Every ``%FILENAME%`` must lie next to the
database (often a symlink into ``pool/``) with ``%CSIZE%`` and ``%SHA256SUM%``. Without
``%PGPSIG%`` (official databases since pacman 6.1) pacman downloads ``<file>.sig``, so
it must exist too.

Databases: files named ``*.db.tar[.gz|.xz|.zst|.bz2]``, and plain ``*.db`` files in a
directory that holds packages (``*.pkg.tar.*``). ``*.files`` databases list paths
inside packages and are not parsed. A ``*.db`` symlink must lead to a file.
"""

from __future__ import annotations

import posixpath
import re
import tarfile
from pathlib import Path

from mirrorhub.indexcheck.common import (
    READ_ERRORS,
    Finding,
    Inventory,
    Plan,
    Progress,
    Reference,
    join,
    open_decompressed,
    parse_sha256,
    parse_size,
    resolve,
)

FORMAT = "arch"
DB_ARCHIVE_RE = re.compile(r"\.db\.tar(?:\.(?:gz|xz|zst|bz2))?$")
PACKAGE_RE = re.compile(r"\.pkg\.tar(?:\.[a-z0-9]+)?$")
ERRORS: tuple[type[BaseException], ...] = (*READ_ERRORS, tarfile.TarError)


def parse_desc(text: str) -> dict[str, list[str]]:
    """Parse a desc file: ``%KEY%`` followed by value lines, sections end at a blank line."""
    fields: dict[str, list[str]] = {}
    key: str | None = None
    for line in text.splitlines():
        if len(line) > 2 and line.startswith("%") and line.endswith("%"):
            key = line[1:-1]
            fields[key] = []
        elif not line:
            key = None
        elif key is not None:
            fields[key].append(line)
    return fields


def _first(fields: dict[str, list[str]], key: str) -> str | None:
    values = fields.get(key)
    return values[0] if values else None


def _databases(inventory: Inventory) -> tuple[list[str], list[str]]:
    """Return (databases to parse, *.db symlinks)."""
    package_dirs = {
        posixpath.dirname(path)
        for path, entry in inventory.items()
        if PACKAGE_RE.search(path) and entry.get("type") in ("file", "symlink")
    }
    databases: list[str] = []
    links: list[str] = []
    for path, entry in inventory.items():
        kind = entry.get("type")
        if kind == "file" and (
            DB_ARCHIVE_RE.search(path)
            or (path.endswith(".db") and posixpath.dirname(path) in package_dirs)
        ):
            databases.append(path)
        elif kind == "symlink" and path.endswith(".db"):
            links.append(path)
    return sorted(databases), sorted(links)


def _parse_database(root: Path, database: str, plan: Plan) -> None:
    base = posixpath.dirname(database)
    with (
        open_decompressed(root / database) as stream,
        tarfile.open(fileobj=stream, mode="r|") as archive,
    ):
        for member in archive:
            if not member.isfile() or posixpath.basename(member.name) != "desc":
                continue
            handle = archive.extractfile(member)
            if handle is None:
                continue
            fields = parse_desc(handle.read().decode("utf-8", errors="replace"))
            names = fields.get("FILENAME") or []
            if not names:
                continue
            path = join(base, names[0])
            if path is None or "/" in names[0]:
                plan.findings.append(Finding("unsafe", names[0], database, "invalid %FILENAME%"))
                continue
            size = parse_size(_first(fields, "CSIZE"))
            sha256 = parse_sha256(_first(fields, "SHA256SUM"))
            plan.references.add(Reference(path, database, size, sha256))
            if not fields.get("PGPSIG"):
                plan.references.add(Reference(f"{path}.sig", database))


def collect(inventory: Inventory, root: Path, plan: Plan, progress: Progress | None = None) -> None:
    """Add the references of every Arch database in the inventory to plan."""
    databases, links = _databases(inventory)
    for link in links:
        target = inventory[link].get("target")
        if isinstance(target, str) and DB_ARCHIVE_RE.search(target):
            plan.formats.add(FORMAT)
            if resolve(inventory, link) is None:
                plan.findings.append(Finding("missing", link, link, "database symlink is broken"))
    for database in databases:
        if progress is not None:
            progress(database)
        plan.formats.add(FORMAT)
        plan.indices.append(database)
        try:
            _parse_database(root, database, plan)
        except ERRORS as exc:
            detail = str(exc) or type(exc).__name__
            plan.findings.append(Finding("unparsable", database, database, detail))
