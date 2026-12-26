"""Trello management API and OAuth callback."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query

from src.app.database import get_db
from src.app.people_flows.service import has
from src.app.sermons.access import get_sermon_actor
from src.app.trello import service

log = logging.getLogger(__name__)
router = APIRouter(tags=["Trello"])
callback_router = APIRouter(tags=["Trello"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)


def _manage(db, actor):
    if not has(db, actor, "integrations.manage"):
        raise HTTPException(403, "Integration permission required")


@router.get("/integrations/trello")
def status(db=DB, actor=Actor):
    manage = has(db, actor, "integrations.manage")
    return service.list_status(db, manage=manage)


@router.post("/integrations/trello/authorize")
def authorize(db=DB, actor=Actor):
    _manage(db, actor)
    return service.start_authorisation(db, actor)


@callback_router.get("/integrations/trello/callback")
def callback(
    db=DB,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    try:
        return service.complete_callback(db, code=code, state=state, error=error)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Trello callback failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Trello authorisation unavailable") from None


@router.post("/integrations/trello/connections/{connection_id}/reauthorise")
def reauthorise(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.reauthorise(db, actor, connection_id)


@router.post("/integrations/trello/connections/{connection_id}/refresh")
def refresh(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.refresh_connection(db, connection_id, force=True)


@router.post("/integrations/trello/connections/{connection_id}/revoke")
def revoke(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.revoke_connection(db, actor, connection_id)


@router.post("/integrations/trello/connections/{connection_id}/pause")
def pause(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.pause_connection(db, actor, connection_id)


@router.post("/integrations/trello/connections/{connection_id}/resume")
def resume(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.resume_connection(db, actor, connection_id)


@router.delete("/integrations/trello/connections/{connection_id}")
def disconnect(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.disconnect_connection(db, actor, connection_id)
