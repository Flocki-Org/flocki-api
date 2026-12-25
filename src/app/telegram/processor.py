"""Process durable Telegram updates after the webhook has acknowledged them."""
from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from types import SimpleNamespace
from fastapi import HTTPException

from sqlalchemy import select, or_, delete
from sqlalchemy.orm import Session

from src.app.database import SessionLocal
from src.app.telegram import client, linking, mapping
from src.app.telegram.crypto import decrypt_token
from src.app.telegram.models import TelegramConfig, TelegramIntegration, TelegramUpdate
from src.app.telegram.service import _now
from src.app.tenancy.context import current_tenant, tenant_context
from src.app.tenancy.session import bind_request_session, bind_registry_session
from src.app.tenancy.models import Tenant
from src.app.tenancy.context import TenantContext

log = logging.getLogger(__name__)
POLL_SECONDS = 5
LEASE = timedelta(minutes=2)
RETENTION = timedelta(days=7)
BATCH = 25


def process_pending(db: Session, limit: int = BATCH) -> int:
    tenant = current_tenant()
    processed = 0
    for _ in range(limit):
        stamp = _now()
        config = db.scalar(select(TelegramConfig).limit(1).with_for_update())
        # Only one in-flight update per church; prevents concurrent callbacks and
        # mapping commands from being applied out of order across instances.
        if db.scalar(select(TelegramUpdate.id).where(
                TelegramUpdate.status == "processing",
                TelegramUpdate.processed_at >= stamp - LEASE).limit(1)) is not None:
            db.rollback()
            break
        query = select(TelegramUpdate).where(or_(
            TelegramUpdate.status == "pending",
            (TelegramUpdate.status == "processing") & (TelegramUpdate.processed_at < stamp - LEASE),
        )).order_by(TelegramUpdate.id).limit(1)
        if db.get_bind().dialect.name == "postgresql":
            query = query.with_for_update(skip_locked=True)
        row = db.scalar(query)
        if row is None:
            db.rollback()
            break
        row_id, update_id = row.id, row.update_id
        valid = bool(config and config.enabled and config.token_encrypted and config.status == "connected"
                     and row.integration_id == config.integration_id and row.config_version == config.config_version
                     and not (tenant and tenant.is_demo))
        if not valid:
            row.status, row.payload, row.processed_at = "ignored", {}, stamp
            db.commit()
            processed += 1
            continue
        # Claim one row durably, then release the database before Telegram calls.
        snapshot = SimpleNamespace(integration_id=config.integration_id, config_version=config.config_version,
                                   bot_id=config.bot_id, token_encrypted=config.token_encrypted)
        payload = row.payload or {}
        row.status, row.processed_at = "processing", stamp
        db.commit()
        preverified = False
        preflight_error = None
        try:
            message = payload.get("message") or {}
            chat = message.get("chat") or {}
            sender = message.get("from") or {}
            if chat.get("type") in mapping.SUPPORTED_CHATS and mapping._command_token(message.get("text") or ""):
                if sender.get("id") and not sender.get("is_bot"):
                    try:
                        mapping._verify_admin_and_bot(snapshot, int(chat["id"]), int(sender["id"]))
                        preverified = True
                    except HTTPException as exc:
                        preflight_error = str(exc.detail)
            # Lock current configuration and take the claimed row again. A
            # reconnect/disable between claim and execution invalidates the update.
            config = db.scalar(select(TelegramConfig).limit(1).with_for_update())
            row = db.get(TelegramUpdate, row_id, with_for_update=True, populate_existing=True)
            if row is None or row.status != "processing" or row.processed_at != stamp:
                db.rollback()
                continue
            reply, chat_id = None, None
            if (not config or not config.enabled or config.status != "connected"
                    or (config.integration_id, config.config_version) != (snapshot.integration_id, snapshot.config_version)):
                row.status = "ignored"
            else:
                if preflight_error is not None:
                    reply, chat_id = preflight_error, chat.get("id")
                else:
                    reply, chat_id = _dispatch(db, config, payload, preverified=preverified)
                row.status = "processed"
            row.payload, row.processed_at = {}, _now()
            db.commit()
            processed += 1
            # The config snapshot contains no expired ORM attributes; do not
            # reopen a DB connection for the network acknowledgement.
            if isinstance(reply, dict) and reply.get("callback_id"):
                _finish_callback(snapshot, reply)
            elif reply and chat_id:
                _reply(snapshot, chat_id, reply)
        except Exception:
            db.rollback()
            failed = db.get(TelegramUpdate, row_id, with_for_update=True)
            if failed is not None and failed.status == "processing" and failed.processed_at == stamp:
                failed.status, failed.payload, failed.processed_at = "failed", {}, _now()
                db.commit()
            log.warning("Telegram update %s failed", update_id)
    # Keep short-lived dedupe IDs without message content, bounded cleanup.
    expired = select(TelegramUpdate.id).where(
        TelegramUpdate.status.in_(("ignored", "processed", "failed")),
        TelegramUpdate.processed_at < _now() - RETENTION,
    ).limit(100)
    db.execute(delete(TelegramUpdate).where(TelegramUpdate.id.in_(expired)))
    db.commit()
    return processed


def _dispatch(db: Session, config: TelegramConfig, payload: dict, *, preverified=False):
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
        return mapping.handle_group_message(db, config, message, preverified=preverified), chat_id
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
            tenants = await asyncio.to_thread(list_enabled_tenants)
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


def list_enabled_tenants():
    with SessionLocal() as db:
        bind_registry_session(db)
        rows = db.execute(select(Tenant.id, Tenant.slug, Tenant.status, Tenant.is_demo)
                          .join(TelegramIntegration, TelegramIntegration.tenant_id == Tenant.id)
                          .where(Tenant.status == "active", Tenant.is_demo.is_(False),
                                 TelegramIntegration.enabled.is_(True))).all()
        return [TenantContext(id=row.id, slug=row.slug, status=row.status, is_demo=row.is_demo) for row in rows]


def _process_tenant(tenant):
    with tenant_context(tenant):
        db = SessionLocal()
        try:
            bind_request_session(db)
            process_pending(db)
        finally:
            db.close()
