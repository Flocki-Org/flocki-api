"""Telegram management API and webhook ingress."""
from __future__ import annotations

import json
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.app.database import get_db
from src.app.people_flows.service import has
from src.app.sermons.access import get_sermon_actor
from src.app.telegram import service
log = logging.getLogger(__name__)
router = APIRouter(tags=["Telegram"])
webhook_router = APIRouter(tags=["Telegram"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)


class TokenInput(BaseModel):
    token: str = Field(min_length=30, max_length=200)
    replace_webhook: bool = False


class TestInput(BaseModel):
    chat_id: int


def _manage(db, actor):
    if not has(db, actor, "integrations.manage"):
        raise HTTPException(403, "Integration permission required")


@router.get("/integrations/telegram")
def status(db=DB, actor=Actor):
    manage = has(db, actor, "integrations.manage")
    return service.public_status(service._config(db), manage=manage)


@router.post("/integrations/telegram/connect")
def connect(data: TokenInput, db=DB, actor=Actor):
    _manage(db, actor)
    return service.connect(db, actor, data.token, replace_webhook=data.replace_webhook)


@router.post("/integrations/telegram/verify")
def verify(db=DB, actor=Actor):
    _manage(db, actor)
    return service.verify(db, actor)


@router.post("/integrations/telegram/test")
def test_message(data: TestInput, db=DB, actor=Actor):
    _manage(db, actor)
    return service.send_test(db, data.chat_id)


@router.post("/integrations/telegram/enable")
def enable(db=DB, actor=Actor):
    _manage(db, actor)
    return service.set_enabled(db, actor, True)


@router.post("/integrations/telegram/disable")
def disable(db=DB, actor=Actor):
    _manage(db, actor)
    return service.set_enabled(db, actor, False)


@router.post("/integrations/telegram/disconnect")
def disconnect(db=DB, actor=Actor):
    _manage(db, actor)
    return service.disconnect(db, actor)


@router.post("/integrations/telegram/rotate")
def rotate(data: TokenInput, db=DB, actor=Actor):
    _manage(db, actor)
    return service.connect(db, actor, data.token, replace_webhook=data.replace_webhook, rotate=True)


@webhook_router.post("/webhooks/telegram/{integration_id}")
async def receive_update(integration_id: str, request: Request):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > service.MAX_UPDATE_BYTES:
        raise HTTPException(413, "Payload too large")
    body = await request.body()
    if len(body) > service.MAX_UPDATE_BYTES:
        raise HTTPException(413, "Payload too large")
    try:
        payload = json.loads(body.decode() or "null")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(422, "Invalid update") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid update")
    integration = service.lookup_integration(integration_id)
    if integration is None:
        raise HTTPException(404, "Not found")
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    try:
        return service.accept_update(integration, secret, payload)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Telegram webhook failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Webhook unavailable") from None
