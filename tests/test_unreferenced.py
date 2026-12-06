"""Package files in pool/ that no index references (hint, phase 3)."""

from __future__ import annotations

from mirrorhub.indexcheck.apt import PACKAGE_RE, unreferenced
from mirrorhub.indexcheck.common import Plan, Reference


def _inventory(*paths: str, links: dict[str, str] | None = None) -> dict[str, dict[str, object]]:
    inventory: dict[str, dict[str, object]] = {path: {"type": "file"} for path in paths}
    for path, target in (links or {}).items():
        inventory[path] = {"type": "symlink", "target": target}
    return inventory


def test_only_unreferenced_package_files_below_referenced_archives() -> None:
    inventory = _inventory(
        "ubuntu/pool/main/a/a_1_amd64.deb",
        "ubuntu/pool/main/b/b_1_amd64.deb",
        "ubuntu/pool/main/b/b_1.dsc",
        "ubuntu/pool/main/b/b_1.orig.tar.xz",
        "ubuntu/pool/main/b/b_1.orig-extra.tar.gz",
        "ubuntu/pool/main/b/b_1.debian.tar.xz",
        "ubuntu/pool/README",
        "ubuntu/dists/noble/Release",
        "other/pool/c.deb",  # no index references anything in this archive
    )
    plan = Plan()
    plan.references.add(Reference("ubuntu/pool/main/a/a_1_amd64.deb", "Packages", 1, None))
    assert unreferenced(plan, inventory) == [
        "ubuntu/pool/main/b/b_1.debian.tar.xz",
        "ubuntu/pool/main/b/b_1.dsc",
        "ubuntu/pool/main/b/b_1.orig-extra.tar.gz",
        "ubuntu/pool/main/b/b_1.orig.tar.xz",
        "ubuntu/pool/main/b/b_1_amd64.deb",
    ]


def test_references_through_symlinks_count() -> None:
    inventory = _inventory("pool/real/x.deb", links={"pool/link": "real"})
    plan = Plan()
    plan.references.add(Reference("pool/link/x.deb", "Packages", 1, None))
    assert unreferenced(plan, inventory) == []


def test_no_references_no_hint() -> None:
    assert unreferenced(Plan(), _inventory("pool/x.deb")) == []


def test_package_names() -> None:
    for name in ("a.deb", "a.udeb", "a.ddeb", "a.dsc", "a.orig.tar.gz", "a.diff.gz"):
        assert PACKAGE_RE.search(name), name
    for name in ("a.deb.sig", "Packages", "a.tar.gz", "README"):
        assert not PACKAGE_RE.search(name), name
