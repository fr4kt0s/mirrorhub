"""Schedules in a local time zone (setting schedule_timezone)."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
from sqlmodel import Session, select

from conftest import TOKEN_RE
from mirrorhub.db import get_engine
from mirrorhub.models import AuditLog, Repository, Schedule
from mirrorhub.services import appsettings, scheduler
from mirrorhub.settings import Settings

BERLIN = ZoneInfo("Europe/Berlin")


def test_daily_time_follows_summer_and_winter_time() -> None:
    winter = scheduler.next_after("0 3 * * *", datetime(2026, 1, 10, 12, 0), BERLIN)
    summer = scheduler.next_after("0 3 * * *", datetime(2026, 7, 10, 12, 0), BERLIN)
    assert winter == datetime(2026, 1, 11, 2, 0)  # 03:00 CET
    assert summer == datetime(2026, 7, 11, 1, 0)  # 03:00 CEST


def test_runs_across_the_clock_changes() -> None:
    def runs(start: datetime, count: int) -> list[datetime]:
        out, run = [], start
        for _ in range(count):
            run = scheduler.next_after("0 3 * * *", run, BERLIN)
            out.append(run)
        return out

    # clocks go forward on 2026-03-29 02:00, back on 2026-10-25 03:00
    assert runs(datetime(2026, 3, 27, 12, 0), 3) == [
        datetime(2026, 3, 28, 2, 0),
        datetime(2026, 3, 29, 1, 0),
        datetime(2026, 3, 30, 1, 0),
    ]
    assert runs(datetime(2026, 10, 23, 12, 0), 3) == [
        datetime(2026, 10, 24, 1, 0),
        datetime(2026, 10, 25, 2, 0),
        datetime(2026, 10, 26, 2, 0),
    ]
    for run in runs(datetime(2026, 3, 27, 12, 0), 5) + runs(datetime(2026, 10, 23, 12, 0), 5):
        assert scheduler.local_time(run, BERLIN).strftime("%H:%M") == "03:00"  # type: ignore[union-attr]


def test_utc_stays_the_default(configured: Settings) -> None:
    with Session(get_engine()) as db:
        assert scheduler.zone_name(db) == "UTC"
        appsettings.set_value(db, scheduler.ZONE_SETTING, "Mars/Olympus")
        assert scheduler.zone_name(db) == "UTC"  # unknown names fall back
    assert scheduler.next_after("0 3 * * *", datetime(2026, 1, 10, 12, 0)) == datetime(
        2026, 1, 11, 3, 0
    )
    for name in ("Europe/Berlin", "UTC", "America/New_York"):
        assert scheduler.valid_zone(name)
    for name in ("", "../etc/passwd", "/etc/localtime", "Mars/Olympus", "europe/berlin"):
        assert not scheduler.valid_zone(name)


def _schedule() -> int:
    with Session(get_engine()) as db:
        repo = Repository(slug="debian", name="Debian")
        db.add(repo)
        db.commit()
        schedule = Schedule(
            repo_id=repo.id or 0,
            job_type="sync",
            cron_expr="0 3 * * *",
            enabled=True,
            next_fire_at=scheduler.next_after("0 3 * * *"),
        )
        db.add(schedule)
        db.commit()
        return schedule.id or 0


def _token(client: TestClient, path: str) -> str:
    match = TOKEN_RE.search(client.get(path).text)
    assert match
    return match.group(1)


def test_set_the_time_zone_on_the_schedules_page(admin: TestClient) -> None:
    schedule_id = _schedule()
    page = admin.get("/schedules").text
    assert 'name="timezone"' in page and 'value="UTC"' in page
    assert "Daily at 03:00 UTC" in page

    refused = admin.post(
        "/schedules/timezone",
        data={"timezone": "Mars/Olympus", "csrf_token": _token(admin, "/schedules")},
    )
    assert refused.status_code == 200 and "Unknown time zone" in refused.text

    saved = admin.post(
        "/schedules/timezone",
        data={"timezone": "Europe/Berlin", "csrf_token": _token(admin, "/schedules")},
    )
    assert saved.status_code == 303
    page = admin.get("/schedules").text
    assert "Daily at 03:00 Europe/Berlin" in page
    assert " 03:00 CET" in page or " 03:00 CEST" in page
    with Session(get_engine()) as db:
        schedule = db.get(Schedule, schedule_id)
        assert schedule is not None and schedule.next_fire_at is not None
        local = scheduler.local_time(schedule.next_fire_at, BERLIN)
        assert local is not None and local.strftime("%H:%M") == "03:00"
        audit = db.exec(
            select(AuditLog).where(AuditLog.action == "settings.schedule_timezone")
        ).one()
        assert audit.detail["to"] == "Europe/Berlin" and audit.detail["schedules_recomputed"] == 1

    helper = admin.post(
        "/schedules/cron-helper",
        data={"cron_expr": "30 4 * * *", "cb_source": "cron"},
        headers={"X-CSRF-Token": _token(admin, "/schedules")},
    )
    assert "Time (Europe/Berlin)" in helper.text and "Daily at 04:30 Europe/Berlin" in helper.text


def test_due_schedules_fire_in_the_zone(configured: Settings) -> None:
    schedule_id = _schedule()
    with Session(get_engine()) as db:
        scheduler.set_zone(db, "Europe/Berlin")
        schedule = db.get(Schedule, schedule_id)
        assert schedule is not None
        schedule.next_fire_at = datetime(2026, 7, 10, 1, 0)
        db.add(schedule)
        db.commit()
        scheduler.fire_due(db, now=datetime(2026, 7, 10, 1, 0) + timedelta(seconds=5))
        db.refresh(schedule)
        assert schedule.next_fire_at == datetime(2026, 7, 11, 1, 0)
