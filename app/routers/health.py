"""Liveness, readiness, and metrics endpoints."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import settings
from app.db import get_db
from app.observability import PROM_CONTENT_TYPE, render_metrics

router = APIRouter()


@router.get("/health")
def health(db: Annotated[Session, Depends(get_db)]):
    try:
        db.execute(select(1))
    except Exception:
        raise HTTPException(503, "database unavailable") from None
    return {
        "status": "ok",
        "mode": "isolated_preview" if settings.preview_mode else "mock_actions",
        "llm": (
            "openai" if (settings.llm_mode == "openai" and settings.openai_api_key) else "mock"
        ),
    }


@router.get("/ready")
def ready(db: Annotated[Session, Depends(get_db)]):
    try:
        db.execute(select(1))
    except Exception:
        raise HTTPException(503, "database unavailable") from None
    return {"status": "ready"}


@router.get("/metrics")
def metrics(db: Annotated[Session, Depends(get_db)]):
    return PlainTextResponse(render_metrics(db), media_type=PROM_CONTENT_TYPE)
