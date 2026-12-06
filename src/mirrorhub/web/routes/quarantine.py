"""Quarantine page: incidents of files that failed the integrity check (operations 4.12)."""

from collections.abc import Iterator
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import RedirectResponse, StreamingResponse
from sqlmodel import Session, select

from mirrorhub.enums import NotifyEvent
from mirrorhub.export import quarantine
from mirrorhub.models import Repository
from mirrorhub.services import audit, notify
from mirrorhub.settings import get_settings
from mirrorhub.web.deps import CurrentUser, client_ip, get_db, render, require_user

router = APIRouter()
# Files offered for download from an incident directory.
DOWNLOADS = {
    quarantine.REPORT: "application/json",
    quarantine.REPORT + ".sha256": "text/plain; charset=utf-8",
    quarantine.ARCHIVE: "application/x-tar",
}


@router.get("/quarantine")
def list_page(
    request: Request,
    _user: CurrentUser = Depends(require_user),
) -> Response:
    """List the quarantine incidents, open ones first."""
    settings = get_settings()
    incidents = quarantine.list_incidents(settings.quarantine_dir)
    incidents.sort(key=lambda info: not info.open)  # stable: newest first within each
    return render(
        request,
        "quarantine/list.html",
        {
            "incidents": incidents,
            "directory": str(settings.quarantine_dir),
            "stored": quarantine.stored_total(settings.quarantine_dir),
            "limit": settings.quarantine_max_total_mb * 1024 * 1024,
            "keep_days": settings.quarantine_keep_days,
        },
    )


def _incident(slug: str, incident_id: str) -> quarantine.IncidentInfo | None:
    return quarantine.load(get_settings().quarantine_dir, slug, incident_id)


@router.get("/quarantine/{slug}/{incident_id}")
def detail(
    slug: str,
    incident_id: str,
    request: Request,
    _user: CurrentUser = Depends(require_user),
) -> Response:
    """Show one incident: the files, what was found, its state."""
    info = _incident(slug, incident_id)
    if info is None:
        return render(request, "error.html", {"status": 404, "detail": "Incident not found"}, 404)
    return render(request, "quarantine/detail.html", {"info": info})


@router.get("/quarantine/{slug}/{incident_id}/download/{name}")
def download(
    slug: str,
    incident_id: str,
    name: str,
    request: Request,
    user: CurrentUser = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Download the report or the archive of an incident (audited)."""
    info = _incident(slug, incident_id)
    if info is None or name not in DOWNLOADS or not (info.directory / name).is_file():
        return render(request, "error.html", {"status": 404, "detail": "File not found"}, 404)
    audit.record(
        db,
        actor=user.admin.username,
        action="quarantine.download",
        ip=client_ip(request),
        target_type="quarantine",
        target_id=f"{slug}/{incident_id}",
        detail={"file": name},
    )
    handle = (info.directory / name).open("rb")

    def chunks() -> Iterator[bytes]:
        with handle:
            while data := handle.read(1024 * 1024):
                yield data

    filename = f"quarantine-{slug}-{incident_id}-{name}"
    return StreamingResponse(
        chunks(),
        media_type=DOWNLOADS[name],
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/quarantine/{slug}/{incident_id}/investigated")
async def investigated(
    slug: str,
    incident_id: str,
    request: Request,
    user: CurrentUser = Depends(require_user),
    db: Session = Depends(get_db),
) -> Response:
    """Mark an incident investigated (with a note); it may be removed after keep_days."""
    info = _incident(slug, incident_id)
    if info is None:
        return Response("not found", status_code=404)
    form = await request.form()
    note = str(form.get("note") or "").strip()
    if not note:
        return render(
            request,
            "quarantine/detail.html",
            {"info": info, "errors": ["Describe what the investigation found"]},
            400,
        )
    now = datetime.now(UTC)
    quarantine.mark_investigated(info, actor=user.admin.username, note=note, now=now)
    audit.record(
        db,
        actor=user.admin.username,
        action="quarantine.investigated",
        ip=client_ip(request),
        target_type="quarantine",
        target_id=f"{slug}/{incident_id}",
        detail={"note": note[:500]},
    )
    repo_id = _repo_id(db, slug)
    notify.enqueue(
        db,
        NotifyEvent.QUARANTINE.value,
        title=f"Quarantine incident investigated: {slug}",
        message=f"{incident_id} marked investigated by {user.admin.username}: {note[:500]}",
        repo_id=repo_id,
        meta={
            "time": now.isoformat(),
            "repo": slug,
            "state": "investigated",
            "incident": incident_id,
            "note": note[:500],
        },
    )
    return RedirectResponse(f"/quarantine/{slug}/{incident_id}", status_code=303)


def _repo_id(db: Session, slug: str) -> int | None:
    row = db.exec(select(Repository).where(Repository.slug == slug)).first()
    return row.id if row is not None else None
