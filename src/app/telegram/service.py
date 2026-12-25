"""Telegram configuration lifecycle and durable webhook acceptance."""
from __future__ import annotations

import logging
import os
import secrets
import time
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.database import SessionLocal, engine, running_on_render
from src.app.telegram import client
from src.app.telegram.crypto import decrypt_token, encrypt_token, hash_secret, redact, secrets_match
from src.app.telegram.models import TelegramConfig, TelegramIntegration, TelegramUpdate
from src.app.tenancy.context import TenantContext, current_tenant, tenant_context
from src.app.tenancy.models import Tenant
from src.app.tenancy.session import bind_registry_session, bind_request_session

log = logging.getLogger(__name__)
MAX_UPDATE_BYTES = 256 * 1024
TOKEN_PATTERN_MIN = 30
ALLOWED_UPDATE_TYPES = frozenset(client.ALLOWED_UPDATES)
RATE_WINDOW_SECONDS = 10
RATE_LIMIT = 30
_rate = {}


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def webhook_origin() -> str:
    override = os.getenv("FLOCKI_TELEGRAM_WEBHOOK_ORIGIN", "").rstrip("/")
    if override:
        return override
    if running_on_render():
        return "https://flocki.cloud/api"
    return os.getenv("FLOCKI_DEV_API_ORIGIN", "http://127.0.0.1:8000").rstrip("/")


def webhook_url(integration_id) -> str:
    return f"{webhook_origin()}/webhooks/telegram/{integration_id}"


def public_status(config: TelegramConfig | None, *, manage: bool) -> dict:
    if not config or config.status == "disconnected" or not config.token_encrypted:
        return dict(configured=False, enabled=False, status="disconnected", manage=manage,
                    bot_id=None, bot_username=None, bot_display_name=None, verified_at=None,
                    webhook_registered_at=None, webhook_url=None, config_version=None, last_error=None)
    return dict(
        configured=True,
        enabled=bool(config.enabled),
        status=config.status,
        manage=manage,
        bot_id=config.bot_id,
        bot_username=config.bot_username,
        bot_display_name=config.bot_display_name,
        verified_at=config.verified_at.isoformat() if config.verified_at else None,
        webhook_registered_at=config.webhook_registered_at.isoformat() if config.webhook_registered_at else None,
        webhook_url=config.webhook_url,
        config_version=config.config_version,
        last_error=config.last_error,
    )


def _config(db: Session) -> TelegramConfig | None:
    return db.scalar(select(TelegramConfig).limit(1))


def _require_config(db: Session) -> TelegramConfig:
    config = _config(db)
    if not config or not config.token_encrypted:
        raise HTTPException(409, "Connect Telegram first")
    return config


def _reject_demo():
    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise HTTPException(409, "External integrations are disabled in demo workspaces")


def _bot_taken(db: Session, bot_id: int, tenant_id) -> bool:
    row = db.scalar(select(TelegramIntegration).where(TelegramIntegration.bot_id == bot_id))
    return bool(row and row.tenant_id != tenant_id)


def _inspect_bot(token: str):
    me = client.call(token, "getMe")
    if not me or not me.get("id") or not me.get("is_bot"):
        raise HTTPException(422, "Telegram token is not a bot")
    return me


def _foreign_webhook(token: str, expected_url: str, replace: bool):
    info = client.call(token, "getWebhookInfo") or {}
    current = (info.get("url") or "").strip()
    if current and current != expected_url and not replace:
        raise HTTPException(409, {
            "code": "foreign_webhook",
            "replace_required": True,
            "detail": "This bot already has a webhook. Confirm replacement to continue.",
        })
    return current


def _register_webhook(token: str, url: str, secret: str):
    client.call(token, "setWebhook", url=url, secret_token=secret,
                allowed_updates=list(client.ALLOWED_UPDATES), drop_pending_updates=False)
    info = client.call(token, "getWebhookInfo") or {}
    if (info.get("url") or "") != url:
        raise HTTPException(503, "Telegram webhook could not be verified")
    return info


def _save_registry(db: Session, *, tenant_id, integration_id, bot_id, secret_hash, enabled, version):
    row = db.get(TelegramIntegration, integration_id) or db.scalar(
        select(TelegramIntegration).where(TelegramIntegration.tenant_id == tenant_id)
    )
    if row is None:
        row = TelegramIntegration(id=integration_id, tenant_id=tenant_id, provider="telegram",
                                  secret_hash=secret_hash, enabled=enabled, config_version=version)
        db.add(row)
    row.bot_id = bot_id
    row.secret_hash = secret_hash
    row.enabled = enabled
    row.config_version = version
    row.updated_at = _now()
    return row


def _release_if_request(db: Session):
    if db is None or db.get_bind() is not engine:
        return db, False
    db.commit()
    db.close()
    return None, True


def _reopen_if_released(db: Session | None, released: bool) -> Session:
    if not released:
        return db
    session = SessionLocal()
    bind_request_session(session)
    return session


def connect(db: Session, actor, token: str, *, replace_webhook=False, rotate=False):
    _reject_demo()
    token = (token or "").strip()
    if len(token) < TOKEN_PATTERN_MIN or ":" not in token:
        raise HTTPException(422, "Enter a BotFather token")
    tenant = current_tenant()
    if tenant is None:
        raise HTTPException(400, "Tenant is required")
    config = _config(db)
    if rotate:
        if not config or not config.token_encrypted:
            raise HTTPException(409, "Connect Telegram first")
    snapshot = None
    if config:
        snapshot = dict(
            integration_id=config.integration_id,
            bot_id=config.bot_id,
            enabled=bool(config.enabled),
            config_version=config.config_version,
            created_by=config.created_by,
        )
    db, released = _release_if_request(db)
    try:
        me = _inspect_bot(token)
        bot_id = int(me["id"])
        if rotate and snapshot and snapshot["bot_id"] and snapshot["bot_id"] != bot_id:
            raise HTTPException(409, "Rotate the token for the connected bot")
        db = _reopen_if_released(db, released)
        if _bot_taken(db, bot_id, tenant.id):
            raise HTTPException(409, "This Telegram bot is already connected to another church")
        db, released_again = _release_if_request(db)
        released = released or released_again
        integration_id = snapshot["integration_id"] if snapshot and snapshot["integration_id"] else uuid4()
        url = webhook_url(integration_id)
        _foreign_webhook(token, url, replace_webhook)
        secret = secrets.token_urlsafe(32)
        _register_webhook(token, url, secret)
    except Exception:
        if released:
            try:
                db = _reopen_if_released(None, True)
                db.close()
            except Exception:
                pass
        raise
    db = _reopen_if_released(db, released)
    try:
        config = _config(db)
        previous_bot = config.bot_id if config else None
        now = _now()
        version = (config.config_version + 1) if config else 1
        keep_enabled = bool(rotate and config and config.enabled)
        if config is None:
            config = TelegramConfig(integration_id=integration_id, created_by=getattr(actor, "id", None),
                                    created_at=now)
            db.add(config)
        config.integration_id = integration_id
        config.bot_id = bot_id
        config.bot_username = me.get("username")
        config.bot_display_name = me.get("first_name")
        config.token_encrypted = encrypt_token(token)
        config.enabled = keep_enabled
        config.status = "connected"
        config.verified_at = now
        config.webhook_registered_at = now
        config.webhook_url = url
        config.last_error = None
        config.config_version = version
        config.updated_by = getattr(actor, "id", None)
        config.updated_at = now
        try:
            _save_registry(db, tenant_id=tenant.id, integration_id=integration_id, bot_id=bot_id,
                           secret_hash=hash_secret(secret), enabled=keep_enabled, version=version)
            from src.app.telegram.linking import invalidate_outstanding
            identity_changed = previous_bot is not None and previous_bot != bot_id
            invalidate_outstanding(db, reason="bot_identity" if identity_changed else "reconnect",
                                   drop_links=identity_changed, drop_maps=identity_changed)
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "This Telegram bot is already connected to another church") from None
        return public_status(config, manage=True)
    finally:
        if released:
            db.close()


def verify(db: Session, actor):
    _reject_demo()
    config = _require_config(db)
    blob = config.token_encrypted
    bot_id = config.bot_id
    expected_url = config.webhook_url or ""
    db, released = _release_if_request(db)
    try:
        me = client.call(decrypt_token(blob), "getMe")
        info = client.call(decrypt_token(blob), "getWebhookInfo") or {}
    except Exception:
        if released:
            db = _reopen_if_released(None, True)
            db.close()
        raise
    db = _reopen_if_released(db, released)
    try:
        config = _require_config(db)
        if int(me["id"]) != bot_id:
            raise HTTPException(409, "Connected bot identity changed")
        if (info.get("url") or "") != expected_url:
            config.last_error = "Webhook URL does not match this church"
            config.status = "error"
            db.commit()
            raise HTTPException(409, "Webhook URL does not match this church")
        config.bot_username = me.get("username")
        config.bot_display_name = me.get("first_name")
        config.verified_at = _now()
        config.status = "connected"
        config.last_error = None
        config.updated_by = getattr(actor, "id", None)
        db.commit()
        return public_status(config, manage=True)
    finally:
        if released:
            db.close()


def send_test(db: Session, chat_id: int):
    _reject_demo()
    config = _require_config(db)
    if not config.enabled:
        raise HTTPException(409, "Enable Telegram before sending a test message")
    blob = config.token_encrypted
    db, released = _release_if_request(db)
    try:
        client.call(decrypt_token(blob), "sendMessage", chat_id=chat_id,
                    text="Flocki Telegram test message")
        return {"sent": True}
    finally:
        if released and db is not None:
            db.close()


def set_enabled(db: Session, actor, enabled: bool):
    _reject_demo()
    config = _require_config(db)
    tenant = current_tenant()
    registry = db.scalar(select(TelegramIntegration).where(TelegramIntegration.tenant_id == tenant.id))
    if enabled and (not registry or not config.webhook_registered_at):
        raise HTTPException(409, "Verify the Telegram webhook before enabling")
    config.enabled = enabled
    config.updated_by = getattr(actor, "id", None)
    config.updated_at = _now()
    if registry:
        registry.enabled = enabled
        registry.updated_at = _now()
    if not enabled:
        from src.app.telegram.linking import invalidate_outstanding
        invalidate_outstanding(db, reason="disable")
    db.commit()
    return public_status(config, manage=True)


def disconnect(db: Session, actor):
    _reject_demo()
    config = _config(db)
    tenant = current_tenant()
    blob = config.token_encrypted if config else None
    expected_url = (config.webhook_url or "") if config else ""
    db, released = _release_if_request(db)
    remote_error = None
    if blob:
        try:
            info = client.call(decrypt_token(blob), "getWebhookInfo") or {}
            current = (info.get("url") or "").strip()
            if current and current == expected_url:
                client.call(decrypt_token(blob), "deleteWebhook", drop_pending_updates=False)
            elif current:
                log.info("Leaving foreign Telegram webhook in place")
        except HTTPException as exc:
            remote_error = redact(exc.detail)
    db = _reopen_if_released(db, released)
    try:
        config = _config(db)
        if remote_error:
            if config:
                config.last_error = remote_error[:180]
                db.commit()
            raise HTTPException(503, "Telegram webhook could not be removed")
        registry = db.scalar(select(TelegramIntegration).where(TelegramIntegration.tenant_id == tenant.id))
        if registry:
            db.delete(registry)
        if config:
            config.token_encrypted = None
            config.enabled = False
            config.status = "disconnected"
            config.bot_id = None
            config.bot_username = None
            config.bot_display_name = None
            config.webhook_url = None
            config.webhook_registered_at = None
            config.last_error = None
            config.updated_by = getattr(actor, "id", None)
            config.updated_at = _now()
            config.config_version = (config.config_version or 1) + 1
        from src.app.telegram.linking import invalidate_outstanding
        invalidate_outstanding(db, reason="disconnect", drop_links=True, drop_maps=True)
        db.commit()
        return public_status(config, manage=True)
    finally:
        if released:
            db.close()


def lookup_integration(integration_id: str):
    try:
        key = UUID(str(integration_id))
    except ValueError:
        return None
    db = SessionLocal()
    try:
        bind_registry_session(db)
        row = db.get(TelegramIntegration, key)
        if row is None:
            return None
        tenant = db.get(Tenant, row.tenant_id)
        if tenant is None:
            return None
        return {
            "id": row.id,
            "tenant": TenantContext(id=tenant.id, slug=tenant.slug, status=tenant.status, is_demo=tenant.is_demo),
            "secret_hash": row.secret_hash,
            "enabled": row.enabled,
            "config_version": row.config_version,
            "bot_id": row.bot_id,
        }
    finally:
        db.close()


def _rate_limited(integration_id) -> bool:
    now = time.monotonic()
    key = str(integration_id)
    stamps = [stamp for stamp in _rate.get(key, []) if now - stamp < RATE_WINDOW_SECONDS]
    if len(stamps) >= RATE_LIMIT:
        _rate[key] = stamps
        return True
    stamps.append(now)
    _rate[key] = stamps
    return False


def validate_update(payload: dict) -> dict:
    update_id = payload.get("update_id")
    if type(update_id) is not int:
        raise HTTPException(422, "Invalid update")
    payload.pop("tenant_id", None)
    payload.pop("tenant", None)
    return payload


def persist_update(db: Session, integration, payload: dict):
    update_id = payload.get("update_id")
    if type(update_id) is not int:
        raise HTTPException(422, "Invalid update")
    tenant = integration["tenant"]
    allowed = any(key in payload for key in ALLOWED_UPDATE_TYPES)
    current = _config(db)
    version_ok = bool(current and current.config_version == integration["config_version"]
                      and current.integration_id == integration["id"])
    enabled = bool(integration["enabled"] and current and current.enabled and version_ok
                   and not tenant.is_demo and allowed)
    status = "pending" if enabled else "ignored"
    existing = db.scalar(select(TelegramUpdate).where(
        TelegramUpdate.integration_id == integration["id"],
        TelegramUpdate.update_id == update_id,
    ))
    if existing:
        return {"ok": True, "duplicate": True}
    db.add(TelegramUpdate(tenant_id=tenant.id, integration_id=integration["id"], update_id=update_id,
                          payload=payload, status=status))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return {"ok": True, "duplicate": True}
    return {"ok": True, "duplicate": False}


def accept_update(integration, secret: str, payload: dict, db: Session | None = None):
    if not secrets_match(secret, integration["secret_hash"]):
        raise HTTPException(403, "Forbidden")
    tenant = integration["tenant"]
    if tenant.status != "active":
        raise HTTPException(404, "Not found")
    if _rate_limited(integration["id"]):
        raise HTTPException(429, "Too many requests")
    payload = validate_update(payload)
    if db is not None:
        return persist_update(db, integration, payload)
    with tenant_context(tenant):
        session = SessionLocal()
        try:
            bind_request_session(session)
            return persist_update(session, integration, payload)
        finally:
            session.close()
