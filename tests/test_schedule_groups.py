"""The schedules page groups schedules by job type in collapsible sections."""

from __future__ import annotations

import re

from fastapi.testclient import TestClient
from sqlmodel import Session

from mirrorhub.db import get_engine
from mirrorhub.models import Repository, Schedule
from mirrorhub.services import scheduler


def _section(page: str, job_type: str) -> str:
    match = re.search(rf'<details[^>]*id="schedules-{job_type}".*?</details>', page, re.S)
    assert match, job_type
    return match.group(0)


def test_schedules_are_grouped_by_job_type(admin: TestClient) -> None:
    with Session(get_engine()) as db:
        repos = {}
        for slug in ("zeta", "alpha"):
            repo = Repository(slug=slug, name=slug)
            db.add(repo)
            db.commit()
            repos[slug] = repo.id or 0
        for slug, job_type, enabled in (
            ("zeta", "sync", True),
            ("alpha", "sync", False),
            ("alpha", "export", True),
        ):
            db.add(
                Schedule(
                    repo_id=repos[slug],
                    job_type=job_type,
                    cron_expr="0 3 * * *",
                    enabled=enabled,
                    next_fire_at=scheduler.next_after("0 3 * * *"),
                )
            )
        db.commit()

    page = admin.get("/schedules").text
    sync, export, rehash = (_section(page, kind) for kind in ("sync", "export", "rehash"))
    assert re.search(r"<details[^>]*\bopen>", sync) and "2 schedules" in sync
    assert "1 enabled" in sync and "Export after sync" in sync
    assert sync.index(">alpha<") < sync.index(">zeta<")  # sorted by repository
    assert "1 schedule," in export and "Export after sync" not in export
    assert not re.search(r"<details[^>]*\bopen>", rehash) and "No rehash schedules" in rehash
    assert 'data-remember="schedules-sync"' in sync
