"""Shared FastAPI helpers for the operator console, demo, and worker routers."""

import logging
import secrets

from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates

from app.config import settings
from app.presentation import snapshot_utc
from app.services import as_utc, audit

logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("commerceops")
templates = Jinja2Templates(directory="app/templates")
templates.env.filters["utc"] = lambda value: (
    as_utc(value).strftime("%d %b %Y · %H:%M UTC") if value else "Not recorded"
)
templates.env.filters["snapshot_utc"] = snapshot_utc
templates.env.globals["preview_mode"] = settings.preview_mode


def heartbeat(db, number, result, completed=False, failed=False):
    audit(
        db,
        "workflow",
        number,
        "work_failed" if failed else "work_completed" if completed else "poll_completed",
        details=result,
    )
    db.commit()
    return result


def operator(request: Request):
    if not request.session.get("operator"):
        raise HTTPException(401, "Sign in to access the operator console")
    return request.session["operator"]


def csrf(request):
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def verify_csrf(request, token):
    expected = request.session.get("csrf", "")
    if not expected or not secrets.compare_digest(expected, token):
        raise HTTPException(403, "invalid CSRF token")
