"""Operator sign-in, sessions and account administration."""

import secrets

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.identity import ROLES, legacy_login, manage_account, managed_login, revoke_session
from app.models import OperatorAccount, OperatorSession, utcnow
from app.routes.deps import admin_operator, csrf, operator, verify_csrf
from app.security import secure_equal
from app.templating import templates

router = APIRouter()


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
    identity_token = None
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
            request.client.host if request.client else "unknown",
            previous_token=request.session.get("identity_token"),
        )
        valid = account is not None
    else:
        valid, retry_after = legacy_login(
            db,
            username,
            password,
            request.client.host if request.client else "unknown",
        )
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
        },
    )


@router.post("/operators/{username}")
def operator_update(
    username: str,
    request: Request,
    action: str = Form(...),
    role: str = Form(""),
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
    try:
        manage_account(
            db,
            username,
            action,
            role=role,
            actor=actor,
            protect_last_admin=True,
            administrator_token=request.session.get("identity_token"),
        )
    except PermissionError:
        db.rollback()
        request.session.clear()
        raise HTTPException(403, "Administrator authorization changed. Sign in again.") from None
    except ValueError as exc:
        db.rollback()
        raise HTTPException(409, str(exc)) from None
    return RedirectResponse("/operators", status_code=303)
