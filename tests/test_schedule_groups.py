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


def _repo(slug: str) -> int:
    with Session(get_engine()) as db:
        repo = Repository(slug=slug, name=slug)
        db.add(repo)
        db.commit()
        return repo.id or 0


def _form(repo_id: int, csrf: str, **extra: str) -> dict[str, str]:
    return {
        "csrf_token": csrf,
        "repo_id": str(repo_id),
        "job_type": "export",
        "cron_expr": "30 4 * * 1,3,5",
        "enabled": "on",
        "chain_export": "inherit",
        **extra,
    }


def test_creating_returns_to_the_new_schedule_and_keeps_the_form(
    admin: TestClient, csrf_token: str
) -> None:
    repo_id = _repo("keep")
    csrf = csrf_token
    response = admin.post("/schedules", data=_form(repo_id, csrf), follow_redirects=False)
    assert response.status_code == 303
    location = response.headers["location"]
    match = re.fullmatch(r"/schedules\?created=(\d+)#schedule-(\d+)", location)
    assert match and match.group(1) == match.group(2)
    schedule_id = match.group(1)

    page = admin.get(location.split("#")[0]).text
    export = _section(page, "export")
    assert f'id="schedule-{schedule_id}" class="saved"' in export
    assert 'data-force-open="1"' in export
    assert "data-force-open" not in _section(page, "sync")
    form = page[
        page.index('id="add-schedule"') : page.index("</form>", page.index('id="add-schedule"'))
    ]
    assert "keeps the values" in form
    assert re.search(rf'<option value="{repo_id}" selected>', form)
    assert re.search(r'<option value="export" selected>', form)


def test_editing_returns_to_the_schedule_with_a_fresh_form(
    admin: TestClient, csrf_token: str
) -> None:
    repo_id = _repo("edited")
    with Session(get_engine()) as db:
        schedule = Schedule(repo_id=repo_id, job_type="sync", cron_expr="0 3 * * *")
        db.add(schedule)
        db.commit()
        schedule_id = schedule.id
    csrf = csrf_token
    response = admin.post(
        f"/schedules/{schedule_id}", data=_form(repo_id, csrf), follow_redirects=False
    )
    assert response.headers["location"] == f"/schedules?saved={schedule_id}#schedule-{schedule_id}"

    page = admin.get(f"/schedules?saved={schedule_id}").text
    assert f'id="schedule-{schedule_id}" class="saved"' in _section(page, "export")
    assert "keeps the values" not in page
