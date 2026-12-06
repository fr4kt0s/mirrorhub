"""Shared database, authentication, CSRF and template dependencies."""

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import Depends, HTTPException, Request, Response
from fastapi.templating import Jinja2Templates
from sqlmodel import Session

from mirrorhub import archfilter, buildinfo, cronhelp
from mirrorhub.db import get_engine
from mirrorhub.models import Admin, AuthSession
from mirrorhub.security import auth, csrf, validators
from mirrorhub.services import gpg, scheduler

log = logging.getLogger("mirrorhub.security")

SESSION_COOKIE = "__Host-mh_session"
PRE_COOKIE = "__Host-mh_pre"
PRE_COOKIE_TTL_S = 3600

BASE_DIR = Path(__file__).parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["ts"] = lambda value: value.strftime("%Y-%m-%d %H:%M:%S") if value else ""
templates.env.filters["cron_text"] = lambda expr: cronhelp.describe(expr, scheduler.zone_name())


def _schedule_time(value: datetime | None) -> str:
    """Format a stored (naive UTC) schedule time in the schedule time zone."""
    local = scheduler.local_time(value, scheduler.zone())
    return local.strftime("%Y-%m-%d %H:%M %Z") if local else ""


templates.env.filters["schedule_time"] = _schedule_time
templates.env.globals["max_extra_files"] = validators.MAX_EXTRA_FILES


def _keyring_keys() -> list[gpg.KeyInfo]:
    """List the keyring for the repository form; empty when gpg cannot read it."""
    try:
        return gpg.list_keys()
    except (gpg.GpgError, OSError):
        return []


templates.env.globals["keyring_keys"] = _keyring_keys
templates.env.globals["wget_arch_groups"] = archfilter.ARCH_GROUPS
templates.env.globals["wget_arch_reject"] = lambda text: archfilter.reject_regex(
    [part for part in str(text or "").replace(",", " ").split() if archfilter.canonical(part)]
)


def _human_bytes(value: int | None) -> str:
    size = float(value or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


templates.env.filters["bytes"] = _human_bytes

NAV: list[tuple[str, str]] = [
    ("Dashboard", "/"),
    ("Repositories", "/repos"),
    ("Jobs", "/jobs"),
    ("Exports", "/exports"),
    ("Schedules", "/schedules"),
    ("Storage", "/storage"),
    ("Presets", "/presets"),
    ("Keys", "/keys"),
    ("Quarantine", "/quarantine"),
    ("Config", "/config"),
    ("Notifications", "/notifications"),
    ("Settings", "/settings"),
    ("Audit log", "/audit"),
]


@dataclass
class CurrentUser:
    """The logged-in admin and the session of the request."""

    admin: Admin
    session: AuthSession


class NotAuthenticated(Exception):
    """No authenticated admin session is available."""


def get_db() -> Iterator[Session]:
    """Yield a database session for one request."""
    with Session(get_engine()) as session:
        yield session


def client_ip(request: Request) -> str:
    """Return the client address of the request (as forwarded by the trusted proxy)."""
    return request.client.host if request.client else ""


def set_cookie(
    response: Response,
    key: str,
    value: str,
    max_age: int,
) -> None:
    """Set a cookie that is Secure, HttpOnly and SameSite=Strict."""
    response.set_cookie(
        key,
        value,
        max_age=max_age,
        path="/",
        secure=True,
        httponly=True,
        samesite="strict",
    )


async def security_context(
    request: Request,
    db: Session = Depends(get_db),
) -> None:
    """Resolve the session and check CSRF for every request (dependency of all routes).

    Stores the user and the CSRF secret in ``request.state``. Unsafe methods need a
    same-origin request and a valid token, else 403 "CSRF validation failed".
    """
    user: CurrentUser | None = None
    secret: str | None = None

    session_token = request.cookies.get(SESSION_COOKIE)
    pre_secret = request.cookies.get(PRE_COOKIE)

    if session_token:
        session = auth.lookup_session(db, session_token)
        if session is not None:
            admin = db.get(Admin, session.admin_id)
            if admin is not None:
                user = CurrentUser(admin=admin, session=session)
                secret = session.csrf_secret

    if secret is None and csrf.valid_secret_format(pre_secret):
        secret = pre_secret

    request.state.user = user
    request.state.csrf_secret = secret

    if request.method in csrf.SAFE_METHODS:
        return

    # Check everything that does not need the body first: a request without CSRF
    # context or from a foreign origin is rejected before this function parses the
    # form. (FastAPI parses Form/File parameters before dependencies run; the request
    # body limit in the Caddyfile bounds those.)
    origin_matches = csrf.origin_ok(request)
    supplied = ""
    if secret is not None and origin_matches:
        supplied = await csrf.extract_token(request)
    token_matches = False

    if secret is not None and supplied:
        try:
            token_matches = csrf.verify_token(secret, supplied)
        except (TypeError, ValueError):
            token_matches = False

    if secret is None:
        reason = "missing_csrf_context"
    elif not origin_matches:
        reason = "origin_mismatch"
    elif not supplied:
        reason = "missing_request_token"
    elif not token_matches:
        reason = "token_mismatch"
    else:
        return

    log.warning(
        "CSRF rejected: reason=%s session_cookie=%s authenticated=%s "
        "pre_cookie=%s pre_cookie_valid=%s request_token=%s origin_matches=%s",
        reason,
        bool(session_token),
        user is not None,
        bool(pre_secret),
        csrf.valid_secret_format(pre_secret),
        bool(supplied or request.headers.get(csrf.HEADER_NAME)),
        origin_matches,
    )
    raise HTTPException(status_code=403, detail="CSRF validation failed")


def require_user(request: Request) -> CurrentUser:
    """Return the logged-in admin; NotAuthenticated (redirect to login) otherwise."""
    user: CurrentUser | None = getattr(request.state, "user", None)
    if user is None:
        raise NotAuthenticated
    return user


def render(
    request: Request,
    name: str,
    context: dict[str, Any] | None = None,
    status_code: int = 200,
) -> Response:
    """Render a template with the CSRF token, user, navigation and version added."""
    secret: str | None = getattr(request.state, "csrf_secret", None)
    fresh = secret is None

    if secret is None:
        secret = csrf.new_secret()
        request.state.csrf_secret = secret

    values: dict[str, Any] = {
        "csrf_token": csrf.make_token(secret),
        "user": getattr(request.state, "user", None),
        "nav": NAV,
        "version": buildinfo.describe(),
    }
    values.update(context or {})

    response = templates.TemplateResponse(
        request,
        name,
        values,
        status_code=status_code,
    )
    if fresh:
        set_cookie(response, PRE_COOKIE, secret, PRE_COOKIE_TTL_S)

    return response
