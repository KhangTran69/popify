"""Operator sign-in, sessions and account administration."""

import secrets
import threading
import time

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.identity import (
    ROLES,
    account_change_version,
    manage_account,
    managed_login,
    revoke_session,
)
from app.models import OperatorAccount, OperatorSession, utcnow
from app.routes.deps import admin_operator, csrf, operator, verify_csrf
from app.security import secure_equal, trusted_client_address
from app.templating import templates

router = APIRouter()


_LOGIN_WINDOW_SECONDS = 15 * 60
_LOGIN_MAX_FAILURES = 5
_LOGIN_BUCKET_LIMIT = 10_000
_LOGIN_ATTEMPTS: dict[str, list[float]] = {}
_LOGIN_ATTEMPTS_LOCK = threading.Lock()


def _login_rate_keys(request: Request, username: str) -> tuple[str, str]:
    client_ip = trusted_client_address(request)
    return (f"ip:{client_ip}", f"account:{username.strip().casefold()}")


def _check_login_attempt(
    request: Request, username: str, password: str, now: float
) -> tuple[bool, int]:
    keys = _login_rate_keys(request, username)
    with _LOGIN_ATTEMPTS_LOCK:
        for key in list(_LOGIN_ATTEMPTS):
            recent = [
                attempted_at
                for attempted_at in _LOGIN_ATTEMPTS[key]
                if now - attempted_at < _LOGIN_WINDOW_SECONDS
            ]
            if recent:
                _LOGIN_ATTEMPTS[key] = recent
            else:
                del _LOGIN_ATTEMPTS[key]
        valid = secure_equal(username, settings.operator_username) and secure_equal(
            password, settings.operator_password
        )
        if valid:
            for key in keys:
                _LOGIN_ATTEMPTS.pop(key, None)
            return True, 0
        waits = [
            max(1, int(_LOGIN_WINDOW_SECONDS - (now - attempts[0])))
            for key in keys
            if len(attempts := _LOGIN_ATTEMPTS.get(key, [])) >= _LOGIN_MAX_FAILURES
        ]
        if waits:
            return False, max(waits)
        for key in keys:
            _LOGIN_ATTEMPTS.setdefault(key, []).append(now)
        while len(_LOGIN_ATTEMPTS) > _LOGIN_BUCKET_LIMIT:
            oldest = min(
                _LOGIN_ATTEMPTS,
                key=lambda key: _LOGIN_ATTEMPTS[key][-1],
            )
            del _LOGIN_ATTEMPTS[oldest]
        return False, 0


@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    return templates.TemplateResponse(
        request, "login.html", {"request": request, "csrf": csrf(request)}
    )


@router.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    csrf_token: str = Form(...),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    now = time.monotonic()
    identity_token = None
    client_address = trusted_client_address(request)
    if settings.preview_mode:
        valid = secure_equal(username, settings.operator_username) and secure_equal(
            password, settings.operator_password
        )
        retry_after = 0
    elif settings.managed_identity:
        account, identity_token, retry_after = managed_login(
            db,
            username,
            password,
            client_address,
            previous_token=request.session.get("identity_token"),
        )
        valid = account is not None
    else:
        valid, retry_after = _check_login_attempt(request, username, password, now)
    if retry_after:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "csrf": csrf(request),
                "error": "Too many sign-in attempts. Try again later.",
            },
            status_code=429,
            headers={"Retry-After": str(retry_after)},
        )
    if not valid:
        return templates.TemplateResponse(
            request,
            "login.html",
            {
                "request": request,
                "csrf": csrf(request),
                "error": "The username or password is incorrect.",
            },
            status_code=401,
        )
    request.session.clear()
    if identity_token:
        request.session["identity_token"] = identity_token
    else:
        request.session["operator"] = username
    request.session["csrf"] = secrets.token_urlsafe(32)
    return RedirectResponse("/", status_code=303)


@router.post("/logout")
def logout(
    request: Request,
    csrf_token: str = Form(...),
    actor=Depends(operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if settings.managed_identity and not settings.preview_mode:
        revoke_session(db, request.session.get("identity_token"), request.state.operator_account)
    request.session.clear()
    return RedirectResponse("/login", status_code=303)


@router.get("/operators", response_class=HTMLResponse)
def operators_page(
    request: Request,
    page: int = Query(1, ge=1, le=1000),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    changed = request.session.pop("operator_change_saved", False) is True
    return render_operators(request, page, actor, db, changed=changed)


def render_operators(request, page, actor, db, *, error=None, changed=False):
    if not settings.managed_identity or settings.preview_mode:
        raise HTTPException(404)
    size = 30
    rows = db.execute(
        select(
            OperatorAccount.id,
            OperatorAccount.username,
            OperatorAccount.role,
            OperatorAccount.active,
            func.count(OperatorSession.token_hash).label("active_sessions"),
            account_change_version(OperatorAccount.id).label("change_version"),
        )
        .outerjoin(
            OperatorSession,
            (OperatorSession.account_id == OperatorAccount.id)
            & (OperatorSession.expires_at > utcnow()),
        )
        .group_by(
            OperatorAccount.id,
            OperatorAccount.username,
            OperatorAccount.role,
            OperatorAccount.active,
        )
        .order_by(OperatorAccount.username)
        .offset((page - 1) * size)
        .limit(size + 1)
    ).all()
    return templates.TemplateResponse(
        request,
        "operators.html",
        {
            "request": request,
            "actor": actor,
            "csrf": csrf(request),
            "title": "Operator accounts",
            "operators": rows[:size],
            "page": page,
            "has_next": len(rows) > size,
            "roles": ROLES,
            "error": error,
            "changed": changed,
        },
        status_code=409 if error else 200,
    )


@router.post("/operators/{username}")
def operator_update(
    username: str,
    request: Request,
    action: str = Form(...),
    role: str = Form(""),
    observed_version: int | None = Form(None, ge=0),
    page: int = Form(1, ge=1, le=1000),
    csrf_token: str = Form(...),
    actor=Depends(admin_operator),
    db: Session = Depends(get_db),
):
    verify_csrf(request, csrf_token)
    if not settings.managed_identity or settings.preview_mode:
        raise HTTPException(404)
    if action not in ("role", "disable", "enable", "revoke"):
        raise HTTPException(422, "Unsupported operator action.")
    if username == actor:
        raise HTTPException(
            409,
            "Use sign out for your own session; another administrator must change your account.",
        )
    browser = "text/html" in request.headers.get("accept", "")
    if observed_version is None:
        message = "Open the current account list before making changes."
        if browser:
            return render_operators(request, page, actor, db, error=message)
        raise HTTPException(409, message)
    try:
        manage_account(
            db,
            username,
            action,
            role=role,
            actor=actor,
            protect_last_admin=True,
            administrator_token=request.session.get("identity_token"),
            observed_version=observed_version,
        )
    except PermissionError:
        db.rollback()
        request.session.clear()
        raise HTTPException(403, "Administrator authorization changed. Sign in again.") from None
    except ValueError as exc:
        db.rollback()
        if browser:
            return render_operators(request, page, actor, db, error=str(exc))
        raise HTTPException(409, str(exc)) from None
    if browser:
        # Only a committed change sets this generic notice; no target
        # username or account details are put in the readable signed cookie.
        request.session["operator_change_saved"] = True
    return RedirectResponse(
        "/operators" if page == 1 else f"/operators?page={page}", status_code=303
    )
