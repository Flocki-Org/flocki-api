"""Telegram management API and webhook ingress."""
from __future__ import annotations

import json
import logging
from starlette.concurrency import run_in_threadpool

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from src.app.database import get_db, running_on_render
from src.app.tenancy.gateway import TENANT_HEADER
from src.app.people_flows.service import has
from src.app.sermons.access import get_sermon_actor
from src.app.domain_events.models import Delivery
from src.app.domain_events.outbox import sanitise_error
from src.app.telegram import linking, mapping, service
from src.app.telegram.delivery import TELEGRAM_DELIVERIES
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


class GroupChallengeInput(BaseModel):
    group_id: int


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


def _person_view(db, actor, person_id):
    if not linking.can_view_person(db, actor, person_id):
        raise HTTPException(403, "People permission required")


def _person_manage(db, actor, person_id):
    linking.require_enabled_tenant()
    if not linking.can_manage_person(db, actor, person_id):
        raise HTTPException(403, "People permission required")


@router.get("/people/{person_id}/integrations/telegram")
def person_status(person_id: int, db=DB, actor=Actor):
    _person_view(db, actor, person_id)
    return linking.status(db, person_id)


@router.post("/people/{person_id}/integrations/telegram/invite")
def person_invite(person_id: int, db=DB, actor=Actor):
    _person_manage(db, actor, person_id)
    return linking.invite(db, actor, person_id)


@router.post("/people/{person_id}/integrations/telegram/approve")
def person_approve(person_id: int, db=DB, actor=Actor):
    linking.require_enabled_tenant()
    if not (has(db, actor, "people.edit") or has(db, actor, "integrations.manage")):
        raise HTTPException(403, "People permission required")
    return linking.approve(db, actor, person_id)


@router.post("/people/{person_id}/integrations/telegram/confirm")
def person_confirm(person_id: int, db=DB, actor=Actor):
    linking.require_enabled_tenant()
    return linking.confirm(db, actor, person_id)


@router.post("/people/{person_id}/integrations/telegram/revoke")
def person_revoke(person_id: int, db=DB, actor=Actor):
    _person_manage(db, actor, person_id)
    return linking.revoke_link(db, actor, person_id)


@router.get("/integrations/telegram/groups")
def group_maps(db=DB, actor=Actor):
    _manage(db, actor)
    return {"items": mapping.list_maps(db)}


@router.post("/integrations/telegram/groups/challenge")
def group_challenge(data: GroupChallengeInput, db=DB, actor=Actor):
    _manage(db, actor)
    linking.require_enabled_tenant()
    return mapping.challenge(db, actor, data.group_id)


@router.post("/integrations/telegram/groups/{mapping_id}/revoke")
def group_revoke(mapping_id: int, db=DB, actor=Actor):
    _manage(db, actor)
    linking.require_enabled_tenant()
    return mapping.revoke_map(db, actor, mapping_id)


def _delivery_view(row: Delivery) -> dict:
    return {
        "id": row.id,
        "event_id": row.event_id,
        "target_kind": row.target_kind,
        "target_id": row.target_id,
        "status": row.status,
        "outcome": row.outcome,
        "attempts": row.attempts,
        "last_error": sanitise_error(row.last_error),
        "provider_message_id": row.provider_message_id,
        "sent_at": row.sent_at.isoformat() if row.sent_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/integrations/telegram/deliveries")
def list_deliveries(db=DB, actor=Actor, status: str | None = None, limit: int = 50):
    _manage(db, actor)
    from sqlalchemy import select
    stmt = select(Delivery).where(Delivery.target_kind.in_(TELEGRAM_DELIVERIES)).order_by(Delivery.id.desc())
    if status:
        stmt = stmt.where(Delivery.status == status)
    rows = list(db.scalars(stmt.limit(max(1, min(limit, 100)))))
    return {"items": [_delivery_view(row) for row in rows]}


@router.post("/integrations/telegram/deliveries/{delivery_id}/retry")
def retry_delivery(delivery_id: int, db=DB, actor=Actor):
    _manage(db, actor)
    linking.require_enabled_tenant()
    from src.app.audit.daos.auditDAO import AuditDAO
    from src.app.domain_events.dispatch import replay_delivery_now

    row = db.get(Delivery, delivery_id)
    if row is None or row.target_kind not in TELEGRAM_DELIVERIES:
        raise HTTPException(404, "Delivery unavailable")
    if not replay_delivery_now(db, delivery_id):
        raise HTTPException(409, "Delivery cannot be retried")
    AuditDAO(db).record("telegram_delivery", delivery_id, "retry", {"status": "pending"}, getattr(actor, "id", None))
    db.commit()
    return {"id": delivery_id, "status": "pending"}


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
    integration = await run_in_threadpool(service.lookup_integration, integration_id)
    if integration is None:
        raise HTTPException(404, "Not found")
    # The integration UUID remains authoritative. In production the
    # authenticated gateway's host-derived tenant must also match it.
    tenant_header = request.headers.get(TENANT_HEADER)
    if (running_on_render() or tenant_header is not None) and tenant_header != integration["tenant"].slug:
        raise HTTPException(404, "Not found")
    secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
    try:
        return await run_in_threadpool(service.accept_update, integration, secret, payload)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Telegram webhook failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Webhook unavailable") from None
