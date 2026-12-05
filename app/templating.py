"""Shared Jinja2 template environment for the operator console."""

import os

from fastapi.templating import Jinja2Templates

from app.config import settings
from app.presentation import snapshot_utc
from app.services import as_utc

templates = Jinja2Templates(directory="app/templates")
templates.env.filters["utc"] = lambda value: (
    as_utc(value).strftime("%d %b %Y · %H:%M UTC") if value else "Not recorded"
)
templates.env.filters["snapshot_utc"] = snapshot_utc
templates.env.globals["preview_mode"] = settings.preview_mode
templates.env.globals["demo_enabled"] = settings.preview_mode or not (
    settings.managed_identity and os.environ.get("POPIFY_ENV", "production").lower() == "production"
)
