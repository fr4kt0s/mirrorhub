"""Shared types and helpers of the repository index check.

Standard library only (plus the ``zstd`` tool for .zst files), so the receiver-side
importer can use the same code.
"""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
import posixpath
import shutil
import subprocess
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import IO, Any, cast

Inventory = dict[str, dict[str, Any]]
Progress = Callable[[str], None]

# Symlink hops followed while resolving one path (as the kernel's MAXSYMLINKS).
MAX_LINKS = 40
# Compression suffixes of index files, in the order a variant is preferred for parsing:
# uncompressed and stdlib formats first, .zst needs the external tool.
SUFFIXES = ("", ".xz", ".gz", ".bz2", ".zst")
UNSUPPORTED_SUFFIXES = (".lz4", ".lzma")

GZIP_MAGIC = b"\x1f\x8b"
XZ_MAGIC = b"\xfd7zXZ\x00"
BZIP2_MAGIC = b"BZh"
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"


class IndexReadError(Exception):
    """An index file cannot be read or decompressed."""


# Exceptions that mean "this index file is damaged or unreadable".
READ_ERRORS: tuple[type[BaseException], ...] = (
    IndexReadError,
    OSError,
    EOFError,
    lzma.LZMAError,
    ValueError,
)


@dataclass(frozen=True, order=True)
class Finding:
    """One problem: kind, the path concerned and the index that names it."""

    # missing | size | sha256 | unparsable | unsafe; sender only (upstream signatures):
    # unlisted | unverified | unsigned | signature | expired | stale | rollback | changed
    kind: str
    path: str
    source: str
    detail: str = ""

    def line(self) -> str:
        """Return the finding as one report line."""
        text = f"{self.kind}: {self.path} (from {self.source})"
        return f"{text}: {self.detail}" if self.detail else text


@dataclass(frozen=True)
class Reference:
    """A file an index names, with the size and SHA-256 it expects (None: not given).

    Optional references (``required=False``) are only compared when the file exists.
    """

    path: str
    source: str
    size: int | None = None
    sha256: str | None = None
    required: bool = True


@dataclass
class Plan:
    """What the indices of a repository reference, and problems found while reading them."""

    formats: set[str] = field(default_factory=set)
    indices: list[str] = field(default_factory=list)
    references: set[Reference] = field(default_factory=set)
    findings: list[Finding] = field(default_factory=list)


def join(base: str, name: str) -> str | None:
    """Join a path from an index to its base; None if it leaves the repository."""
    if not name or name.startswith("/") or "\\" in name:
        return None
    if any(ord(character) < 32 for character in name):
        return None
    joined = posixpath.normpath(posixpath.join(base, name))
    if joined in (".", "..") or joined.startswith("../"):
        return None
    return joined


def resolve(inventory: Inventory, path: str) -> str | None:
    """Follow symlinks through the inventory, also in directory components.

    Return the path of the regular file path leads to, or None (missing, broken or
    escaping link, loop, not a regular file).
    """
    parts = path.split("/")
    hops = 0
    index = 0
    while index < len(parts):
        prefix = "/".join(parts[: index + 1])
        entry = inventory.get(prefix)
        if entry is not None and entry.get("type") == "symlink":
            hops += 1
            target = entry.get("target") or ""
            if hops > MAX_LINKS or not isinstance(target, str) or target.startswith("/"):
                return None
            rest = parts[index + 1 :]
            joined = posixpath.normpath(posixpath.join(posixpath.dirname(prefix), target, *rest))
            if joined in (".", "..") or joined.startswith("../"):
                return None
            parts = joined.split("/")
            index = 0
            continue
        index += 1
    final = "/".join(parts)
    entry = inventory.get(final)
    return final if entry is not None and entry.get("type") == "file" else None


def stem(path: str) -> str:
    """Return path without a known compression suffix."""
    for suffix in (*SUFFIXES[1:], *UNSUPPORTED_SUFFIXES):
        if path.endswith(suffix):
            return path[: -len(suffix)]
    return path


def preferred_variant(inventory: Inventory, base: str) -> str | None:
    """Return the variant of index base (without suffix) that is best to parse."""
    for suffix in SUFFIXES:
        if resolve(inventory, base + suffix) is not None:
            return base + suffix
    return None


@contextmanager
def open_decompressed(path: Path) -> Iterator[IO[bytes]]:
    """Open a file and decompress it by its magic bytes (gzip, xz, bzip2, zstd, none)."""
    with path.open("rb") as raw:
        head = raw.read(6)
        raw.seek(0)
        if head.startswith(GZIP_MAGIC):
            with gzip.GzipFile(fileobj=raw) as stream:
                yield cast(IO[bytes], stream)
        elif head.startswith(XZ_MAGIC):
            with lzma.LZMAFile(raw) as stream:
                yield cast(IO[bytes], stream)
        elif head.startswith(BZIP2_MAGIC):
            with bz2.BZ2File(raw) as stream:
                yield cast(IO[bytes], stream)
        elif head.startswith(ZSTD_MAGIC):
            with _zstd(path) as stream:
                yield stream
        else:
            yield raw


@contextmanager
def _zstd(path: Path) -> Iterator[IO[bytes]]:
    tool = shutil.which("zstd")
    if tool is None:
        raise IndexReadError("zstd is not installed")
    process = subprocess.Popen(  # noqa: S603 - fixed tool, file path as argument
        [tool, "-dcq", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    assert process.stdout is not None
    completed = False
    try:
        yield process.stdout
        completed = True
    finally:
        process.stdout.close()
        code = process.wait()
    if completed and code != 0:
        raise IndexReadError(f"zstd failed with exit code {code}")


def text_lines(stream: IO[bytes]) -> Iterator[str]:
    """Iterate over the lines of a binary stream as UTF-8 (undecodable bytes replaced)."""
    yield from io.TextIOWrapper(stream, encoding="utf-8", errors="replace", newline=None)


def stanzas(lines: Iterable[str], wanted: frozenset[str]) -> Iterator[dict[str, str]]:
    """Parse deb822 paragraphs, keeping only the wanted fields (lower-case names).

    Continuation lines are joined with newlines; other fields are skipped while
    streaming, so large Packages files need little memory.
    """
    current: dict[str, str] = {}
    name: str | None = None
    for raw in lines:
        line = raw.rstrip("\r\n")
        if not line.strip():
            if current:
                yield current
                current = {}
            name = None
            continue
        if line[0] in " \t":
            if name is not None:
                current[name] += "\n" + line.strip()
            continue
        key, separator, value = line.partition(":")
        key = key.strip().lower()
        if separator and key in wanted:
            current[key] = value.strip()
            name = key
        else:
            name = None
    if current:
        yield current


def parse_size(value: str | None) -> int | None:
    """Return a non-negative size from an index field, None if absent or malformed."""
    if value is None or not value.strip().isdigit():
        return None
    return int(value.strip())


def parse_sha256(value: str | None) -> str | None:
    """Return a lower-case SHA-256 hex digest from an index field, None if malformed."""
    if value is None:
        return None
    digest = value.strip().lower()
    if len(digest) != 64 or any(character not in "0123456789abcdef" for character in digest):
        return None
    return digest
