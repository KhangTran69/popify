"""Operator authentication, role and CSRF dependencies shared by all routers."""

import secrets

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.identity import session_account
from app.security import secure_equal


def operator(request: Request, db: Session = Depends(get_db)):
    if settings.managed_identity and not settings.preview_mode:
        # Ordinary managed mutations hold account/session read locks through the
        # business transaction. Account administration uses its own serialized
        # revalidation instead, avoiding inverted account lock order.
        lock_mutation = request.method in {"POST", "PUT", "PATCH", "DELETE"} and not (
            request.url.path.startswith("/operators/") or request.url.path == "/logout"
        )
        account = session_account(
            db, request.session.get("identity_token"), lock_mutation=lock_mutation
        )
        if account:
            request.state.operator_account = account
            request.state.operator_role = account.role
            request.state.operator_name = account.username
            return account.username
    else:
        actor = request.session.get("operator")
        if isinstance(actor, str) and actor and secure_equal(actor, settings.operator_username):
            request.state.operator_role = "admin"
            request.state.operator_name = actor
            return actor
    request.session.clear()
    raise HTTPException(401, "Sign in to access the operator console")


def verify_mutation_actor(request, db, actor):
    """Recheck managed identity after waiting on business-record locks."""
    if not settings.managed_identity or settings.preview_mode:
        return
    account = session_account(
        db, request.session.get("identity_token"), lock_mutation=True
    )
    if (
        account is None
        or account.username != actor
        or account.role != request.state.operator_role
    ):
        request.session.clear()
        raise HTTPException(401, "Sign in again before submitting this action")


def require_roles(*roles):
    def authorized(request: Request, actor=Depends(operator)):
        if request.state.operator_role not in roles:
            raise HTTPException(403, "Your operator role cannot perform this action.")
        return actor

    return authorized


support_operator = require_roles("admin", "support")
review_operator = require_roles("admin", "reviewer")
admin_operator = require_roles("admin")


def csrf(request):
    token = request.session.get("csrf")
    if not token:
        token = secrets.token_urlsafe(32)
        request.session["csrf"] = token
    return token


def verify_csrf(request, token):
    if settings.managed_identity:
        fetch_sites = request.headers.getlist("sec-fetch-site")
        if len(fetch_sites) > 1 or (
            fetch_sites and fetch_sites[0].lower() not in {"same-origin", "none"}
        ):
            raise HTTPException(403, "Cross-origin form submission denied")
        origins = request.headers.getlist("origin")
        if len(origins) > 1 or (
            origins
            and (
                origins[0] == "null"
                or (settings.operator_origin and origins != [settings.operator_origin])
            )
        ):
            raise HTTPException(403, "Cross-origin form submission denied")
    expected = request.session.get("csrf", "")
    if not expected or not secure_equal(expected, token):
        raise HTTPException(403, "invalid CSRF token")
