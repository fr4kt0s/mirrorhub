"""Symlink chains that leave the repository root (security check 2026-12-05)."""

from __future__ import annotations

import pytest

from mirrorhub.verify import escaping_links


def test_chain_through_another_link_escapes() -> None:
    """``d/l2 -> l/..`` looks like ``d`` but is the parent of the root via ``d/l -> ..``."""
    links = {"d/l": "..", "d/l2": "l/..", "d/l3": "l/../.."}
    assert escaping_links(links) == ["d/l2", "d/l3"]


@pytest.mark.parametrize(
    "links",
    [
        {"database.db": "database.tar.gz"},
        {"d/l": ".."},  # the root itself
        {"pool/x": "../dists", "dists/s": "../pool/x/.."},  # chain that stays inside
        {"current": "dists/noble", "dists/stable": "noble"},
        {"missing": "nowhere/../file"},  # dangling targets are not followed
    ],
)
def test_links_inside_the_root_pass(links: dict[str, str]) -> None:
    assert escaping_links(links) == []


def test_textual_escapes_and_absolute_targets() -> None:
    assert escaping_links({"a/b": "../../c", "a/c": "/etc", "ok": "a/b"}) == ["a/b", "a/c", "ok"]


def test_loops_do_not_escape_and_terminate() -> None:
    assert escaping_links({"a": "b", "b": "a", "x/y": "../z", "z": "x/y"}) == []
