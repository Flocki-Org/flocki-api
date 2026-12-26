"""Board webhook registration. HTTP to Trello happens after the local commit."""
from __future__ import annotations

from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.tenancy.context import require_tenant
from src.app.trello import client
from src.app.trello.mapping import _mapping, _require_live_connection
from src.app.trello.models import TrelloWebhookRegistration
from src.app.trello.service import _reject_demo, access_token_for
from src.app.trello.webhooks import new_registration_id, webhook_url


def public_registration(row: TrelloWebhookRegistration | None) -> dict:
    if row is None:
        return {"id": None, "status": "disconnected", "callback_url": None, "trello_webhook_id": None}
    return {
        "id": str(row.id),
        "status": row.status,
        "callback_url": row.callback_url,
        "trello_webhook_id": row.trello_webhook_id,
        "board_mapping_id": str(row.board_mapping_id),
    }


def _active_registration(db: Session, mapping_id) -> TrelloWebhookRegistration | None:
    return db.scalar(select(TrelloWebhookRegistration).where(
        TrelloWebhookRegistration.board_mapping_id == mapping_id,
        TrelloWebhookRegistration.status != "disconnected",
    ))


def register_webhook(db: Session, mapping_id) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id)
    connection = _require_live_connection(db, mapping.connection_id)
    existing = _active_registration(db, mapping.id)
    if existing is not None and existing.status == "active" and existing.trello_webhook_id:
        return public_registration(existing)
    tenant = require_tenant()
    row = existing or TrelloWebhookRegistration(
        id=UUID(new_registration_id()),
        tenant_id=tenant.id,
        connection_id=connection.id,
        board_mapping_id=mapping.id,
        trello_board_id=mapping.trello_board_id,
        callback_url="",
        status="pending",
    )
    if existing is None:
        db.add(row)
        db.flush()
    row.callback_url = webhook_url(row.id)
    row.status = "pending"
    db.commit()
    token = access_token_for(db, connection.id)
    callback_url = row.callback_url
    board_id = mapping.trello_board_id
    description = f"Flocki {mapping.ministry_id}"
    registration_id = row.id
    # Release the request connection before the Trello HEAD/create round trip.
    db.commit()
    created = client.create_webhook(
        token,
        callback_url=callback_url,
        board_id=board_id,
        description=description,
    )
    row = db.get(TrelloWebhookRegistration, registration_id)
    row.trello_webhook_id = str(created["id"])
    row.status = "active"
    db.commit()
    return public_registration(row)


def disconnect_registration(db: Session, row: TrelloWebhookRegistration, *, token: str | None = None) -> None:
    webhook_id = row.trello_webhook_id
    row.status = "disconnected"
    row.trello_webhook_id = None
    db.commit()
    if token and webhook_id:
        try:
            client.delete_webhook(token, webhook_id)
        except HTTPException:
            pass


def unregister_webhook(db: Session, mapping_id) -> dict:
    _reject_demo()
    mapping = _mapping(db, mapping_id)
    row = _active_registration(db, mapping.id)
    if row is None:
        return public_registration(None)
    token = None
    try:
        token = access_token_for(db, mapping.connection_id)
    except HTTPException:
        token = None
    db.commit()
    disconnect_registration(db, row, token=token)
    return public_registration(None)


def disconnect_mapping_webhooks(db: Session, mapping_id) -> None:
    rows = list(db.scalars(select(TrelloWebhookRegistration).where(
        TrelloWebhookRegistration.board_mapping_id == mapping_id,
        TrelloWebhookRegistration.status != "disconnected",
    )))
    for row in rows:
        row.status = "disconnected"
        row.trello_webhook_id = None


def disconnect_connection_webhooks(db: Session, connection_id) -> None:
    rows = list(db.scalars(select(TrelloWebhookRegistration).where(
        TrelloWebhookRegistration.connection_id == connection_id,
        TrelloWebhookRegistration.status != "disconnected",
    )))
    for row in rows:
        row.status = "disconnected"
        row.trello_webhook_id = None
