"""Trello webhook signature, registration lookup, and durable inbox persist."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import re
import secrets

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.database import SessionLocal, running_on_render
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant
from src.app.tenancy.session import bind_registry_session, bind_request_session
from src.app.trello.models import TrelloSyncInbox, TrelloWebhookRegistration
from src.app.trello.oauth import _setting

log = logging.getLogger(__name__)
MAX_WEBHOOK_BYTES = 256 * 1024
LIVE_REGISTRATION = frozenset({"pending", "active"})
_REGISTRATION_ID = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def webhook_origin() -> str:
    override = os.getenv("FLOCKI_TRELLO_WEBHOOK_ORIGIN", "").rstrip("/")
    if override:
        return override
    if running_on_render():
        from src.app.tenancy.context import current_tenant
        tenant = current_tenant()
        if tenant is None:
            raise HTTPException(503, "Trello webhook origin is unavailable")
        return f"https://{tenant.slug}.flocki.cloud/api"
    return os.getenv("FLOCKI_DEV_API_ORIGIN", "http://127.0.0.1:8000").rstrip("/")


def webhook_url(registration_id) -> str:
    return f"{webhook_origin()}/webhooks/trello/{registration_id}"


def new_registration_id() -> str:
    """Return an opaque registration id without constructing a UUID object."""
    hex_id = secrets.token_hex(16)
    return f"{hex_id[:8]}-{hex_id[8:12]}-{hex_id[12:16]}-{hex_id[16:20]}-{hex_id[20:]}"


def parse_registration_id(value) -> str | None:
    text = str(value or "")
    if not _REGISTRATION_ID.fullmatch(text):
        return None
    return text.lower()


def sign_webhook(body: bytes, callback_url: str, secret: str | None = None) -> str:
    # Trello signs HMAC-SHA1 over the raw body plus the exact registered callback URL.
    key = (secret if secret is not None else _setting("CLIENT_SECRET")).encode()
    digest = hmac.new(key, body + callback_url.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def signatures_match(provided: str, body: bytes, callback_url: str) -> bool:
    expected = sign_webhook(body, callback_url)
    return hmac.compare_digest(provided or "", expected)


def lookup_registration(registration_id: str) -> dict | None:
    key = parse_registration_id(registration_id)
    if key is None:
        return None
    db = SessionLocal()
    try:
        bind_registry_session(db)
        row = db.get(TrelloWebhookRegistration, key)
        if row is None:
            return None
        tenant = db.get(Tenant, row.tenant_id)
        if tenant is None:
            return None
        return {
            "id": row.id,
            "tenant": TenantContext(id=tenant.id, slug=tenant.slug, status=tenant.status, is_demo=tenant.is_demo),
            "connection_id": row.connection_id,
            "board_mapping_id": row.board_mapping_id,
            "trello_board_id": row.trello_board_id,
            "callback_url": row.callback_url,
            "status": row.status,
        }
    finally:
        db.close()


def _minimal_payload(payload: dict) -> dict:
    action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
    data = action.get("data") if isinstance(action.get("data"), dict) else {}
    card = data.get("card") if isinstance(data.get("card"), dict) else {}
    board = data.get("board") if isinstance(data.get("board"), dict) else {}
    list_before = data.get("listBefore") if isinstance(data.get("listBefore"), dict) else {}
    list_after = data.get("listAfter") if isinstance(data.get("listAfter"), dict) else {}
    model = payload.get("model") if isinstance(payload.get("model"), dict) else {}
    webhook = payload.get("webhook") if isinstance(payload.get("webhook"), dict) else {}
    creator = action.get("memberCreator") if isinstance(action.get("memberCreator"), dict) else {}
    return {
        "action_id": action.get("id"),
        "action_type": action.get("type"),
        "action_date": action.get("date"),
        "card_id": card.get("id"),
        "board_id": board.get("id") or model.get("id"),
        "list_before_id": list_before.get("id"),
        "list_after_id": list_after.get("id") or card.get("idList"),
        "webhook_id": webhook.get("id"),
        "model_id": model.get("id"),
        "comment_id": action.get("id") if action.get("type") == "commentCard" else None,
        "member_id": creator.get("id") or data.get("idMember"),
    }


def persist_webhook(registration: dict, body: bytes) -> dict:
    try:
        payload = json.loads(body.decode() or "null")
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(422, "Invalid webhook") from None
    if not isinstance(payload, dict):
        raise HTTPException(422, "Invalid webhook")
    action = payload.get("action") if isinstance(payload.get("action"), dict) else {}
    action_id = str(action.get("id") or "").strip()
    if not action_id:
        raise HTTPException(422, "Invalid webhook")
    board_id = _minimal_payload(payload).get("board_id")
    if board_id and board_id != registration["trello_board_id"]:
        raise HTTPException(422, "Webhook board does not match the registration")
    tenant = registration["tenant"]
    if tenant.status != "active" or tenant.is_demo:
        raise HTTPException(404, "Not found")
    status = "ignored" if registration["status"] not in LIVE_REGISTRATION else "pending"
    with tenant_context(tenant):
        db = SessionLocal()
        try:
            bind_request_session(db)
            db.add(TrelloSyncInbox(
                registration_id=registration["id"],
                action_id=action_id,
                payload=_minimal_payload(payload),
                status=status,
            ))
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return {"ok": True, "duplicate": True}
            return {"ok": True, "duplicate": False}
        except HTTPException:
            raise
        except Exception:
            db.rollback()
            log.warning("Trello webhook persist failed")
            raise HTTPException(503, "Webhook unavailable") from None
        finally:
            db.close()


def accept_webhook(registration: dict, signature: str, body: bytes) -> dict:
    if not signatures_match(signature, body, registration["callback_url"]):
        from src.app.domain_events.outbox import count
        count("trello_signature_failures")
        raise HTTPException(401, "Invalid webhook signature")
    if registration["status"] == "disconnected":
        raise HTTPException(410, "Webhook registration is disconnected")
    return persist_webhook(registration, body)
