"""APT repositories: Release/InRelease → index files → files in pool/.

- Every file listed in the SHA256 section of a Release file is compared (size and
  SHA-256) when it exists. A listed file that is absent is fine: a mirror holds a
  subset of architectures and components, and Release names uncompressed variants
  that are not shipped.
- With ``Acquire-By-Hash: yes``, ``by-hash/SHA256/<digest>`` must exist next to each
  present index, if the mirror holds any by-hash file below that Release file (tools
  that do not mirror by-hash are not reported).
- ``Packages`` and ``Sources`` (one variant each) are parsed; every file they name
  must exist with the size and SHA-256 they give. Contents, Translation, dep11 and
  other indices name paths inside packages or no files; only the Release comparison
  covers them.
- Packages or Sources files that no Release file lists (flat repositories without
  Release) are parsed as well.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Mapping
from pathlib import Path

from mirrorhub.indexcheck.common import (
    READ_ERRORS,
    SUFFIXES,
    UNSUPPORTED_SUFFIXES,
    Finding,
    Inventory,
    Plan,
    Progress,
    Reference,
    join,
    open_decompressed,
    parse_sha256,
    parse_size,
    preferred_variant,
    resolve,
    stanzas,
    stem,
    text_lines,
)

FORMAT = "apt"
RELEASE_NAMES = ("InRelease", "Release")
INDEX_NAMES = frozenset({"Packages", "Sources"})
INDEX_RE = re.compile(
    r"(?:^|/)(Packages|Sources)(?:"
    + "|".join(re.escape(suffix) for suffix in (*SUFFIXES[1:], *UNSUPPORTED_SUFFIXES))
    + r")?$"
)
BY_HASH = "by-hash/SHA256"
RELEASE_FIELDS = frozenset({"sha256", "acquire-by-hash"})
PACKAGES_FIELDS = frozenset({"filename", "size", "sha256"})
SOURCES_FIELDS = frozenset({"directory", "checksums-sha256", "files"})


def release_text(data: str) -> str:
    """Return the signed text of an InRelease file (or a Release file unchanged)."""
    lines = data.splitlines()
    if not lines or lines[0].strip() != "-----BEGIN PGP SIGNED MESSAGE-----":
        return data
    index = 1
    while index < len(lines) and lines[index].strip():  # armor headers ("Hash: ...")
        index += 1
    body: list[str] = []
    for line in lines[index + 1 :]:
        if line.strip() == "-----BEGIN PGP SIGNATURE-----":
            break
        body.append(line[2:] if line.startswith("- ") else line)
    return "\n".join(body) + "\n"


def _checksum_lines(value: str) -> list[tuple[str, int | None, str]]:
    """Parse "<digest> <size> <name>" lines of a multi-line checksum field."""
    entries: list[tuple[str, int | None, str]] = []
    for line in value.splitlines():
        fields = line.split()
        if len(fields) == 3:
            entries.append((fields[0].lower(), parse_size(fields[1]), fields[2]))
    return entries


def archive_root(index: str) -> str:
    """Directory that Filename and Directory fields are relative to."""
    parts = index.split("/")
    if "dists" in parts[:-1]:
        return "/".join(parts[: parts.index("dists")])
    return posixpath.dirname(index)


def release_files(inventory: Inventory) -> list[str]:
    """Release files to parse: InRelease, else Release, per directory."""
    found: dict[str, set[str]] = {}
    for path, entry in inventory.items():
        if entry.get("type") != "file":
            continue
        directory, _, name = path.rpartition("/")
        if name in RELEASE_NAMES:
            found.setdefault(directory, set()).add(name)
    chosen: list[str] = []
    for directory, names in sorted(found.items()):
        name = "InRelease" if "InRelease" in names else "Release"
        chosen.append(f"{directory}/{name}" if directory else name)
    return chosen


def _by_hash_directories(inventory: Inventory) -> set[str]:
    """Directories that hold a by-hash/SHA256 directory (where by-hash was mirrored)."""
    marker = "/" + BY_HASH + "/"
    directories: set[str] = set()
    for path in inventory:
        position = ("/" + path).find(marker)
        if position >= 0:
            directories.add(path[: max(position - 1, 0)] if position else "")
    return directories


def _parse_release(
    inventory: Inventory,
    root: Path,
    release: str,
    by_hash_dirs: set[str],
    plan: Plan,
    verified: Mapping[str, str | None] | None,
) -> set[str]:
    """Add the references of one Release file; return the index stems it lists.

    With ``verified`` (sender, mirrorhub.upstreamsig), a Release in it is parsed from
    the signed text given there, or not at all if the value is None (its signature
    failed; that finding comes from the signature check). Others are read from root.
    """
    base = posixpath.dirname(release)
    if verified is not None and release in verified:
        text = verified[release]
        plan.indices.append(release)
        if text is None:
            return set()
    else:
        try:
            data = (root / release).read_text(encoding="utf-8", errors="replace")
        except READ_ERRORS as exc:
            plan.findings.append(Finding("unparsable", release, release, str(exc)))
            return set()
        plan.indices.append(release)
        text = release_text(data)
    fields = next(stanzas(text.splitlines(), RELEASE_FIELDS), {})
    # Only where the mirror holds by-hash at all below this Release file: tools that do
    # not mirror by-hash would otherwise be reported for every index.
    by_hash = fields.get("acquire-by-hash", "").strip().lower() == "yes" and any(
        not base or directory == base or directory.startswith(base + "/")
        for directory in by_hash_dirs
    )
    listed: set[str] = set()
    for digest, size, name in _checksum_lines(fields.get("sha256", "")):
        path = join(base, name)
        if path is None:
            plan.findings.append(Finding("unsafe", name, release, "path leaves the repository"))
            continue
        listed.add(stem(path))
        plan.references.add(Reference(path, release, size, parse_sha256(digest), required=False))
        if by_hash and resolve(inventory, path) is not None:
            hashed = f"{posixpath.dirname(path)}/{BY_HASH}/{digest}"
            plan.references.add(Reference(hashed, release, size, parse_sha256(digest)))
    return listed


def _parse_packages(root: Path, index: str, plan: Plan) -> None:
    base = archive_root(index)
    with open_decompressed(root / index) as stream:
        for stanza in stanzas(text_lines(stream), PACKAGES_FIELDS):
            name = stanza.get("filename")
            if not name:
                continue
            path = join(base, name)
            if path is None:
                plan.findings.append(Finding("unsafe", name, index, "path leaves the repository"))
                continue
            size = parse_size(stanza.get("size"))
            plan.references.add(Reference(path, index, size, parse_sha256(stanza.get("sha256"))))


def _parse_sources(root: Path, index: str, plan: Plan) -> None:
    base = archive_root(index)
    with open_decompressed(root / index) as stream:
        for stanza in stanzas(text_lines(stream), SOURCES_FIELDS):
            directory = join(base, stanza.get("directory", ""))
            if directory is None:
                plan.findings.append(
                    Finding("unsafe", stanza.get("directory", ""), index, "invalid Directory")
                )
                continue
            entries = _checksum_lines(stanza.get("checksums-sha256", ""))
            with_digest = bool(entries)
            if not entries:  # only MD5 (Files): compare sizes
                entries = _checksum_lines(stanza.get("files", ""))
            for digest, size, name in entries:
                path = join(directory, name)
                if path is None or "/" in name:
                    plan.findings.append(Finding("unsafe", name, index, "invalid file name"))
                    continue
                sha256 = parse_sha256(digest) if with_digest else None
                plan.references.add(Reference(path, index, size, sha256))


def _parse_index(inventory: Inventory, root: Path, index_stem: str, plan: Plan) -> None:
    variant = preferred_variant(inventory, index_stem)
    if variant is None:
        unsupported = [
            index_stem + suffix
            for suffix in UNSUPPORTED_SUFFIXES
            if resolve(inventory, index_stem + suffix) is not None
        ]
        if unsupported:
            plan.findings.append(
                Finding("unparsable", unsupported[0], unsupported[0], "compression not supported")
            )
        return
    resolved = resolve(inventory, variant)
    assert resolved is not None
    plan.indices.append(variant)
    try:
        if posixpath.basename(index_stem) == "Packages":
            _parse_packages(root, resolved, plan)
        else:
            _parse_sources(root, resolved, plan)
    except READ_ERRORS as exc:
        plan.findings.append(
            Finding("unparsable", variant, variant, str(exc) or type(exc).__name__)
        )


def collect(
    inventory: Inventory,
    root: Path,
    plan: Plan,
    progress: Progress | None = None,
    verified: Mapping[str, str | None] | None = None,
) -> None:
    """Add the references of every APT index in the inventory to plan.

    ``verified`` maps Release paths to their signed text (None: signature failed, do not
    parse). An index file below the directory of a signed Release that this Release
    does not list gets a finding ``unlisted``: nothing protects it.
    """
    releases = release_files(inventory)
    by_hash_dirs = _by_hash_directories(inventory) if releases else set()
    handled: set[str] = set()
    for release in releases:
        if progress is not None:
            progress(release)
        listed = _parse_release(inventory, root, release, by_hash_dirs, plan, verified)
        plan.formats.add(FORMAT)
        handled |= listed
        for index_stem in sorted(listed):
            if posixpath.basename(index_stem) in INDEX_NAMES:
                if progress is not None:
                    progress(index_stem)
                _parse_index(inventory, root, index_stem, plan)

    # Packages/Sources that no Release file lists (flat repositories without Release).
    unlisted: set[str] = set()
    for path, entry in inventory.items():
        if entry.get("type") != "file" or "/by-hash/" in f"/{path}":
            continue
        if INDEX_RE.search(path) and stem(path) not in handled:
            unlisted.add(stem(path))
    signed = [
        posixpath.dirname(release) for release, text in (verified or {}).items() if text is not None
    ]
    for index_stem in sorted(unlisted):
        if progress is not None:
            progress(index_stem)
        plan.formats.add(FORMAT)
        covering = next((d for d in signed if not d or index_stem.startswith(d + "/")), None)
        if covering is not None:
            release = next(r for r in verified or {} if posixpath.dirname(r) == covering)
            plan.findings.append(
                Finding(
                    "unlisted",
                    preferred_variant(inventory, index_stem) or index_stem,
                    release,
                    "index file not listed in the signed Release",
                )
            )
        _parse_index(inventory, root, index_stem, plan)


# Package files of an APT archive: binary packages and the parts of source packages.
PACKAGE_RE = re.compile(
    r"\.(?:deb|udeb|ddeb|dsc)$|\.(?:orig|debian)(?:-[^/.]+)?\.tar(?:\.[a-z0-9]+)?$|\.diff\.gz$"
)


def unreferenced(plan: Plan, inventory: Inventory) -> list[str]:
    """Package files below an archive's pool/ that no parsed index references (sorted).

    A hint, never a finding: a file nobody installs through APT, but one that is served
    by path. Only archives the plan holds references for are looked at (the directory
    above ``pool/`` of a referenced file). Expected when indices are filtered but the
    pool is not (wget filters).
    """
    referenced: set[str] = set()
    roots: set[str] = set()
    for reference in plan.references:
        resolved = resolve(inventory, reference.path) or reference.path
        referenced.add(resolved)
        for path in (reference.path, resolved):
            position = ("/" + path).find("/pool/")
            if position >= 0:
                roots.add(path[: max(position - 1, 0)] if position else "")
    if not roots:
        return []
    prefixes = tuple(f"{root}/pool/" if root else "pool/" for root in roots)
    return sorted(
        path
        for path, entry in inventory.items()
        if entry.get("type") == "file"
        and path.startswith(prefixes)
        and PACKAGE_RE.search(path)
        and path not in referenced
    )
