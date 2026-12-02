"""Repository index check (mirrorhub.indexcheck): APT and Arch."""

from __future__ import annotations

import gzip
import hashlib
import io
import lzma
import os
import shutil
import subprocess
import tarfile
from pathlib import Path
from typing import Any

import pytest

from mirrorhub import indexcheck
from mirrorhub.indexcheck import apt
from mirrorhub.indexcheck.common import Inventory, resolve

# ---------------------------------------------------------------- helpers


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write(root: Path, relative: str, data: bytes) -> bytes:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _link(root: Path, relative: str, target: str) -> None:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.symlink_to(target)


def _inventory(root: Path) -> Inventory:
    """files.json-shaped inventory of a tree (files and symlinks)."""
    inventory: Inventory = {}
    for directory, dirnames, filenames in os.walk(root):
        for name in [*filenames, *dirnames]:
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if path.is_symlink():
                inventory[relative] = {"type": "symlink", "target": os.readlink(path)}
            elif path.is_file():
                data = path.read_bytes()
                inventory[relative] = {"type": "file", "size": len(data), "sha256": _sha(data)}
    return inventory


def _check(root: Path, inventory: Inventory | None = None) -> indexcheck.Report:
    return indexcheck.check(inventory if inventory is not None else _inventory(root), root)


def _kinds(report: indexcheck.Report) -> list[tuple[str, str]]:
    return [(finding.kind, finding.path) for finding in report.findings]


def _clearsign(text: str) -> str:
    escaped = "".join(
        f"- {line}" if line.startswith("-") else line for line in text.splitlines(True)
    )
    return (
        "-----BEGIN PGP SIGNED MESSAGE-----\nHash: SHA512\n\n"
        f"{escaped}"
        "-----BEGIN PGP SIGNATURE-----\n\niQIzBAEBCgAdFiEE\n-----END PGP SIGNATURE-----\n"
    )


DEB_A = b"package a" * 100
DEB_B = b"package b" * 50
DSC = b"Format: 3.0 (quilt)\n"
ORIG = b"orig tarball" * 20


def _packages(*debs: tuple[str, bytes], sha: str | None = None) -> bytes:
    text = ""
    for filename, data in debs:
        text += f"Package: {Path(filename).stem}\nVersion: 1.0\nDescription: test\n multi line\n"
        text += f"Filename: {filename}\nSize: {len(data)}\nSHA256: {sha or _sha(data)}\n\n"
    return text.encode()


def _sources() -> bytes:
    return (
        "Package: hello\nDirectory: pool/main/h/hello\nChecksums-Sha256:\n"
        f" {_sha(DSC)} {len(DSC)} hello_1.0.dsc\n"
        f" {_sha(ORIG)} {len(ORIG)} hello_1.0.orig.tar.gz\n\n"
    ).encode()


def _apt_repo(root: Path, *, by_hash: bool = False, signed: bool = True) -> dict[str, bytes]:
    """A small APT repository: one suite, amd64 Packages.gz, Sources.xz, pool files."""
    _write(root, "pool/main/a/a/a_1.0_amd64.deb", DEB_A)
    _write(root, "pool/main/b/b/b_1.0_amd64.deb", DEB_B)
    _write(root, "pool/main/h/hello/hello_1.0.dsc", DSC)
    _write(root, "pool/main/h/hello/hello_1.0.orig.tar.gz", ORIG)
    plain = _packages(
        ("pool/main/a/a/a_1.0_amd64.deb", DEB_A), ("pool/main/b/b/b_1.0_amd64.deb", DEB_B)
    )
    indices = {
        "main/binary-amd64/Packages.gz": gzip.compress(plain, mtime=0),
        "main/source/Sources.xz": lzma.compress(_sources()),
        "main/i18n/Translation-en.bz2": b"BZh not really parsed",
    }
    for name, data in indices.items():
        _write(root, f"dists/bookworm/{name}", data)
        if by_hash:
            directory = str(Path(f"dists/bookworm/{name}").parent)
            _write(root, f"{directory}/by-hash/SHA256/{_sha(data)}", data)
    lines = "".join(f" {_sha(data)} {len(data):>8} {name}\n" for name, data in indices.items())
    # the uncompressed variant is listed but not shipped
    lines += f" {_sha(plain)} {len(plain):>8} main/binary-amd64/Packages\n"
    release = "Origin: Test\nSuite: stable\nCodename: bookworm\n"
    if by_hash:
        release += "Acquire-By-Hash: yes\n"
    release += f"MD5Sum:\n {'0' * 32} 1 ignored\nSHA256:\n{lines}"
    if signed:
        _write(root, "dists/bookworm/InRelease", _clearsign(release).encode())
    else:
        _write(root, "dists/bookworm/Release", release.encode())
    _link(root, "dists/stable", "bookworm")
    return indices


# ---------------------------------------------------------------- common


def test_resolve_follows_links_in_directory_components() -> None:
    inventory: Inventory = {
        "dists/stable": {"type": "symlink", "target": "bookworm"},
        "dists/bookworm/Release": {"type": "file", "size": 1, "sha256": ""},
        "loop": {"type": "symlink", "target": "loop"},
        "out": {"type": "symlink", "target": "../x"},
    }
    assert resolve(inventory, "dists/stable/Release") == "dists/bookworm/Release"
    assert resolve(inventory, "dists/stable/missing") is None
    assert resolve(inventory, "loop") is None
    assert resolve(inventory, "out") is None


def test_tree_without_indices_has_no_formats(tmp_path: Path) -> None:
    _write(tmp_path, "files/tool.tar.gz", b"x")
    _write(tmp_path, "data/cache.db", b"SQLite format 3\x00")
    report = _check(tmp_path)
    assert report.ok
    assert report.formats == []
    assert report.references == 0


# ---------------------------------------------------------------- APT


def test_release_text_strips_the_clearsign_envelope() -> None:
    text = "Origin: X\nSHA256:\n abc 1 -dash\n"
    stripped = apt.release_text(_clearsign(text))
    assert stripped == text


@pytest.mark.parametrize("signed", [True, False])
def test_complete_apt_repository(tmp_path: Path, signed: bool) -> None:
    _apt_repo(tmp_path, signed=signed)
    report = _check(tmp_path)
    assert report.ok, report.lines()
    assert report.formats == ["apt"]
    # Release (InRelease or Release), Packages.gz, Sources.xz
    assert report.indices == 3
    # 4 listed by Release (one absent) + 2 debs + 2 source files
    assert report.references == 8


def test_missing_and_damaged_pool_files(tmp_path: Path) -> None:
    _apt_repo(tmp_path)
    (tmp_path / "pool/main/a/a/a_1.0_amd64.deb").unlink()
    (tmp_path / "pool/main/b/b/b_1.0_amd64.deb").write_bytes(b"short")
    (tmp_path / "pool/main/h/hello/hello_1.0.dsc").write_bytes(DSC.upper())  # same size
    report = _check(tmp_path)
    assert _kinds(report) == [
        ("missing", "pool/main/a/a/a_1.0_amd64.deb"),
        ("sha256", "pool/main/h/hello/hello_1.0.dsc"),
        ("size", "pool/main/b/b/b_1.0_amd64.deb"),
    ]
    assert report.findings[0].source == "dists/bookworm/main/binary-amd64/Packages.gz"
    assert report.findings[1].source == "dists/bookworm/main/source/Sources.xz"
    assert "expected 450, found 5" in report.findings[2].line()


def test_unknown_digests_are_not_compared(tmp_path: Path) -> None:
    """Before packing, an export's inventory has empty digests for changed files."""
    _apt_repo(tmp_path)
    (tmp_path / "pool/main/h/hello/hello_1.0.dsc").write_bytes(DSC.upper())
    inventory = _inventory(tmp_path)
    inventory["pool/main/h/hello/hello_1.0.dsc"]["sha256"] = ""
    plan = indexcheck.collect(inventory, tmp_path)
    assert indexcheck.evaluate(plan, inventory).ok
    inventory["pool/main/h/hello/hello_1.0.dsc"]["sha256"] = _sha(DSC.upper())
    assert _kinds(indexcheck.evaluate(plan, inventory)) == [
        ("sha256", "pool/main/h/hello/hello_1.0.dsc")
    ]


def test_index_not_matching_release(tmp_path: Path) -> None:
    _apt_repo(tmp_path)
    index = tmp_path / "dists/bookworm/main/i18n/Translation-en.bz2"
    index.write_bytes(index.read_bytes().replace(b"BZh", b"BZz"))
    report = _check(tmp_path)
    assert _kinds(report) == [("sha256", "dists/bookworm/main/i18n/Translation-en.bz2")]
    assert report.findings[0].source == "dists/bookworm/InRelease"


def test_by_hash_checked_only_where_mirrored(tmp_path: Path) -> None:
    indices = _apt_repo(tmp_path, by_hash=True)
    assert _check(tmp_path).ok
    digest = _sha(indices["main/source/Sources.xz"])
    (tmp_path / f"dists/bookworm/main/source/by-hash/SHA256/{digest}").unlink()
    assert _kinds(_check(tmp_path)) == [
        ("missing", f"dists/bookworm/main/source/by-hash/SHA256/{digest}")
    ]


def test_by_hash_not_reported_when_the_mirror_has_none(tmp_path: Path) -> None:
    root = tmp_path
    _apt_repo(root, by_hash=True)
    for directory in root.rglob("by-hash"):
        shutil.rmtree(directory)
    assert _check(root).ok


def test_pool_symlinks_and_broken_links(tmp_path: Path) -> None:
    _apt_repo(tmp_path)
    real = tmp_path / "pool/main/a/a/a_1.0_amd64.deb"
    _write(tmp_path, "store/a.deb", real.read_bytes())
    real.unlink()
    _link(tmp_path, "pool/main/a/a/a_1.0_amd64.deb", "../../../../store/a.deb")
    assert _check(tmp_path).ok
    (tmp_path / "store/a.deb").unlink()
    assert _kinds(_check(tmp_path)) == [("missing", "pool/main/a/a/a_1.0_amd64.deb")]


def test_flat_repository_without_release(tmp_path: Path) -> None:
    _write(tmp_path, "debs/x_1_all.deb", DEB_A)
    _write(tmp_path, "debs/Packages", _packages(("./x_1_all.deb", DEB_A)))
    report = _check(tmp_path)
    assert report.ok, report.lines()
    assert report.references == 1
    (tmp_path / "debs/x_1_all.deb").unlink()
    assert _kinds(_check(tmp_path)) == [("missing", "debs/x_1_all.deb")]


def test_paths_leaving_the_repository_are_reported(tmp_path: Path) -> None:
    _write(tmp_path, "Packages", _packages(("../../etc/passwd", b"x")))
    assert _kinds(_check(tmp_path)) == [("unsafe", "../../etc/passwd")]


def test_damaged_index_is_unparsable(tmp_path: Path) -> None:
    _apt_repo(tmp_path)
    index = tmp_path / "dists/bookworm/main/binary-amd64/Packages.gz"
    index.write_bytes(index.read_bytes()[:30])
    report = _check(tmp_path)
    kinds = _kinds(report)
    assert ("unparsable", "dists/bookworm/main/binary-amd64/Packages.gz") in kinds
    # the Release comparison reports it as well
    assert ("size", "dists/bookworm/main/binary-amd64/Packages.gz") in kinds


def test_prefers_an_uncompressed_variant(tmp_path: Path) -> None:
    _write(tmp_path, "a.deb", DEB_A)
    _write(tmp_path, "Packages", _packages(("a.deb", DEB_A)))
    _write(tmp_path, "Packages.gz", b"not gzip at all")
    report = _check(tmp_path)
    assert report.ok, report.lines()


# ---------------------------------------------------------------- Arch


def _desc(name: str, data: bytes, *, pgpsig: bool = False, sha: str | None = None) -> bytes:
    text = (
        f"%FILENAME%\n{name}\n\n%NAME%\n{name.split('-')[0]}\n\n"
        f"%CSIZE%\n{len(data)}\n\n%SHA256SUM%\n{sha or _sha(data)}\n\n"
    )
    if pgpsig:
        text += "%PGPSIG%\niQEzBAABCAAdFiEE\n\n"
    return text.encode()


def _db(entries: dict[str, bytes], compression: str = "gz") -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        for directory, desc in entries.items():
            info = tarfile.TarInfo(f"{directory}/desc")
            info.size = len(desc)
            archive.addfile(info, io.BytesIO(desc))
    raw = buffer.getvalue()
    if compression == "gz":
        return gzip.compress(raw, mtime=0)
    if compression == "xz":
        return lzma.compress(raw)
    if compression == "zst":
        return subprocess.run(
            ["zstd", "-q", "-c"], input=raw, capture_output=True, check=True
        ).stdout
    return raw


PKG_A = b"arch package a" * 40
PKG_B = b"arch package b" * 30


def _arch_repo(root: Path, compression: str = "gz", **desc: Any) -> None:
    """core/os/x86_64 with packages symlinked into pool/packages, as on Arch mirrors."""
    names = {"a-1.0-1-x86_64.pkg.tar.zst": PKG_A, "b-2.0-1-any.pkg.tar.zst": PKG_B}
    for name, data in names.items():
        _write(root, f"pool/packages/{name}", data)
        _write(root, f"pool/packages/{name}.sig", b"sig")
        _link(root, f"core/os/x86_64/{name}", f"../../../pool/packages/{name}")
        _link(root, f"core/os/x86_64/{name}.sig", f"../../../pool/packages/{name}.sig")
    entries = {
        name.removesuffix(".pkg.tar.zst"): _desc(name, data, **desc) for name, data in names.items()
    }
    archive = f"core.db.tar.{compression}" if compression != "none" else "core.db.tar"
    _write(root, f"core/os/x86_64/{archive}", _db(entries, compression))
    _link(root, "core/os/x86_64/core.db", archive)
    _write(root, "core/os/x86_64/core.files.tar.gz", b"files database, not parsed")
    _link(root, "core/os/x86_64/core.files", "core.files.tar.gz")
    _write(root, "core/os/x86_64/core.db.tar.gz.old", b"old")


@pytest.mark.parametrize("compression", ["gz", "xz", "none"])
def test_complete_arch_repository(tmp_path: Path, compression: str) -> None:
    _arch_repo(tmp_path, compression)
    report = _check(tmp_path)
    assert report.ok, report.lines()
    assert report.formats == ["arch"]
    assert report.indices == 1
    assert report.references == 4  # two packages, two signatures


@pytest.mark.skipif(shutil.which("zstd") is None, reason="zstd not installed")
def test_arch_database_with_zstd(tmp_path: Path) -> None:
    _arch_repo(tmp_path, "zst")
    assert _check(tmp_path).ok


def test_arch_missing_and_damaged_packages(tmp_path: Path) -> None:
    _arch_repo(tmp_path)
    (tmp_path / "pool/packages/a-1.0-1-x86_64.pkg.tar.zst").unlink()
    (tmp_path / "pool/packages/b-2.0-1-any.pkg.tar.zst.sig").unlink()
    (tmp_path / "pool/packages/b-2.0-1-any.pkg.tar.zst").write_bytes(PKG_B.upper())
    report = _check(tmp_path)
    assert _kinds(report) == [
        ("missing", "core/os/x86_64/a-1.0-1-x86_64.pkg.tar.zst"),
        ("missing", "core/os/x86_64/b-2.0-1-any.pkg.tar.zst.sig"),
        ("sha256", "core/os/x86_64/b-2.0-1-any.pkg.tar.zst"),
    ]
    assert {finding.source for finding in report.findings} == {"core/os/x86_64/core.db.tar.gz"}


def test_arch_signature_in_database_needs_no_sig_file(tmp_path: Path) -> None:
    _arch_repo(tmp_path, pgpsig=True)
    for path in (tmp_path / "pool/packages").glob("*.sig"):
        path.unlink()
    report = _check(tmp_path)
    assert report.ok, report.lines()
    assert report.references == 2


def test_arch_broken_database_symlink_and_damaged_database(tmp_path: Path) -> None:
    _arch_repo(tmp_path)
    database = tmp_path / "core/os/x86_64/core.db.tar.gz"
    database.write_bytes(database.read_bytes()[:40])
    report = _check(tmp_path)
    assert ("unparsable", "core/os/x86_64/core.db.tar.gz") in _kinds(report)
    database.unlink()
    assert _kinds(_check(tmp_path)) == [("missing", "core/os/x86_64/core.db")]


def test_plain_db_file_only_next_to_packages(tmp_path: Path) -> None:
    _write(tmp_path, "repo/x-1-1-any.pkg.tar.zst", PKG_A)
    _write(tmp_path, "repo/x-1-1-any.pkg.tar.zst.sig", b"sig")
    _write(tmp_path, "repo/custom.db", _db({"x-1-1": _desc("x-1-1-any.pkg.tar.zst", PKG_A)}))
    _write(tmp_path, "other/cache.db", b"SQLite format 3\x00")
    report = _check(tmp_path)
    assert report.ok, report.lines()
    assert report.indices == 1


# ---------------------------------------------------------------- report


def test_report_summary_and_message(tmp_path: Path) -> None:
    _apt_repo(tmp_path)
    (tmp_path / "pool/main/a/a/a_1.0_amd64.deb").unlink()
    (tmp_path / "pool/main/b/b/b_1.0_amd64.deb").unlink()
    report = _check(tmp_path)
    summary = report.summary(limit=1)
    assert summary["findings"] == 2
    assert summary["kinds"] == {"missing": 2}
    assert summary["formats"] == ["apt"]
    assert len(summary["lines"]) == 1
    message = report.message(limit=1)
    assert message.startswith("repository index check found 2 problem(s): missing: pool/")
    assert message.endswith("… and 1 more")
