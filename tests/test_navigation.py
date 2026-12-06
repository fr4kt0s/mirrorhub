"""Sidebar navigation: groups, current page, phone menu and attention hints."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path

from fastapi.testclient import TestClient

from mirrorhub.export import quarantine
from mirrorhub.export.manifest import snapshot
from mirrorhub.indexcheck.common import Finding
from mirrorhub.web.deps import NAV_GROUPS, NAV_TOP, nav_is_active, navigation


def _summaries(page: str) -> list[str]:
    found = re.findall(r"<summary>(.*?)</summary>", page)
    return [re.sub(r"<[^>]+>", "", text).strip() for text in found]


def test_groups_in_order_and_every_page_once() -> None:
    assert [group.label for group in NAV_GROUPS] == ["Mirrors", "Operations", "Administration"]
    hrefs = [href for _, href in NAV_TOP] + [href for g in NAV_GROUPS for _, href in g.pages]
    assert len(hrefs) == len(set(hrefs))
    assert ("GPG keys", "/keys") in NAV_GROUPS[0].pages
    assert ("Quarantine", "/quarantine") in NAV_GROUPS[1].pages


def test_active_matching_includes_sub_pages_but_not_for_the_dashboard() -> None:
    assert nav_is_active("/repos/3/edit", "/repos")
    assert not nav_is_active("/repos", "/")
    assert nav_is_active("/", "/")
    assert not nav_is_active("/reposx", "/repos")
    nav = navigation("/exports/12")
    active = [g["key"] for g in nav["groups"] if g["active"]]
    assert active == ["operations"]


def test_page_shows_groups_and_opens_the_current_one(admin: TestClient) -> None:
    page = admin.get("/keys").text
    assert _summaries(page) == ["Mirrors", "Operations", "Administration"]
    assert '<a href="/keys" class="active" aria-current="page">GPG keys</a>' in page
    groups = re.findall(r'<details class="nav-group"[^>]*>', page)
    assert len(groups) == 3
    assert "data-force-open" in groups[0]  # Mirrors holds the current page
    assert all("data-force-open" not in g for g in groups[1:])
    assert all('data-remember="nav.' in g and " open" in g for g in groups)


def test_every_sidebar_page_opens(admin: TestClient) -> None:
    for _, href in [*NAV_TOP, *(page for g in NAV_GROUPS for page in g.pages)]:
        response = admin.get(href)
        assert response.status_code == 200, href
        assert f'<a href="{href}" class="active" aria-current="page">' in response.text, href


def test_phone_menu_button_needs_script(admin: TestClient) -> None:
    page = admin.get("/").text
    button = re.search(r'<button[^>]*id="menu-toggle"[^>]*>', page)
    assert button is not None
    assert "hidden" in button.group(0)  # app.js shows it; without script the list stays visible
    assert 'aria-controls="main-nav"' in button.group(0)
    assert '<nav id="main-nav" aria-label="Main">' in page
    assert "setupMenu" in admin.get("/static/app.js").text


def test_open_quarantine_incident_is_hinted(admin: TestClient, tmp_path: Path) -> None:
    assert 'class="nav-badge"' not in admin.get("/").text

    root = tmp_path / "tree"
    (root / "pool").mkdir(parents=True)
    (root / "pool" / "a.deb").write_bytes(b"tampered")
    files = quarantine.candidates([Finding("sha256", "pool/a.deb", "P")], snapshot(root))
    incident = quarantine.isolate(
        tmp_path / "quarantine",
        "noble",
        7,
        1,
        root,
        files,
        context={"upstream": "archive.example.org/ubuntu", "tool": "rsync"},
        max_incident_bytes=10**9,
        max_total_bytes=10**9,
        now=datetime(2026, 12, 6, 12, tzinfo=UTC),
    )
    assert incident is not None

    page = admin.get("/").text
    assert '<span class="nav-badge">1 open</span>' in page
    operations = page.split('data-remember="nav.operations"', 1)[1].split("</summary>", 1)[0]
    assert '<span class="nav-hint">1 open</span>' in operations
