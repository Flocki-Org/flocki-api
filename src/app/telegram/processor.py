"""Process durable Telegram updates after the webhook has acknowledged them."""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.database import SessionLocal
from src.app.telegram import client, linking, mapping
from src.app.telegram.crypto import decrypt_token
from src.app.telegram.models import TelegramConfig, TelegramUpdate
from src.app.telegram.service import _now
from src.app.tenancy.context import current_tenant, tenant_context
from src.app.tenancy.session import bind_request_session
from src.app.tenancy.workers import list_active_tenants

log = logging.getLogger(__name__)
POLL_SECONDS = 2
BATCH = 25


def process_pending(db: Session, limit: int = BATCH) -> int:
    config = db.scalar(select(TelegramConfig).limit(1))
    tenant = current_tenant()
    query = select(TelegramUpdate).where(TelegramUpdate.status == "pending").order_by(TelegramUpdate.id).limit(limit)
    if db.get_bind().dialect.name == "postgresql":
        query = query.with_for_update(skip_locked=True)
    rows = list(db.scalars(query))
    processed = 0
    for row in rows:
        try:
            reply = None
            chat_id = None
            if not config or not config.enabled or not config.token_encrypted or (tenant and tenant.is_demo):
                row.status = "ignored"
            else:
                reply, chat_id = _dispatch(db, config, row.payload or {})
                row.status = "processed"
            row.processed_at = _now()
            db.commit()
            processed += 1
            if isinstance(reply, dict) and reply.get("callback_id") and config and config.token_encrypted:
                _finish_callback(config, reply)
            elif reply and chat_id and config and config.token_encrypted:
                _reply(config, chat_id, reply)
        except Exception:
            db.rollback()
            failed = db.get(TelegramUpdate, row.id)
            if failed is not None:
                failed.status = "failed"
                failed.processed_at = _now()
                db.commit()
            log.warning("Telegram update %s failed", row.update_id)
    return processed


def _dispatch(db: Session, config: TelegramConfig, payload: dict):
    if payload.get("callback_query"):
        from src.app.telegram.rosters import handle_callback
        return handle_callback(db, config, payload.get("callback_query") or {}), None
    if payload.get("my_chat_member"):
        mapping.handle_membership(db, config, payload)
        return None, None
    message = payload.get("message") or {}
    if message.get("migrate_to_chat_id") or message.get("migrate_from_chat_id"):
        mapping.handle_migration(db, message)
        return None, None
    chat = message.get("chat") or {}
    chat_type = chat.get("type")
    chat_id = chat.get("id")
    if chat_type == "private":
        return linking.handle_private_message(db, config, message), chat_id
    if chat_type in mapping.SUPPORTED_CHATS:
        return mapping.handle_group_message(db, config, message), chat_id
    return None, None


def _finish_callback(config: TelegramConfig, result: dict):
    token = decrypt_token(config.token_encrypted)
    try:
        client.call(token, "answerCallbackQuery", callback_query_id=result["callback_id"],
                    text=(result.get("toast") or "")[:180])
    except Exception:
        log.warning("Telegram callback acknowledgement failed")
    edit = result.get("edit")
    if not edit:
        return
    try:
        client.call(token, "editMessageText", chat_id=edit["chat_id"], message_id=edit["message_id"],
                    text=edit["text"], parse_mode="HTML", disable_web_page_preview=True)
    except Exception:
        log.warning("Telegram roster message edit failed")


def _reply(config: TelegramConfig, chat_id: int, text: str):
    try:
        client.call(decrypt_token(config.token_encrypted), "sendMessage", chat_id=chat_id, text=text)
    except Exception:
        log.warning("Telegram reply failed")


async def run(stop: asyncio.Event):
    while not stop.is_set():
        try:
            tenants = await asyncio.to_thread(list_active_tenants)
            for tenant in tenants:
                if stop.is_set():
                    break
                if tenant.is_demo:
                    continue
                await asyncio.to_thread(_process_tenant, tenant)
        except Exception:
            log.warning("Telegram update processor failed")
        try:
            await asyncio.wait_for(stop.wait(), timeout=POLL_SECONDS)
        except asyncio.TimeoutError:
            continue


def _process_tenant(tenant):
    with tenant_context(tenant):
        db = SessionLocal()
        try:
            bind_request_session(db)
            process_pending(db)
        finally:
            db.close()
