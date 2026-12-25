"""Telegram configuration lifecycle and durable webhook acceptance."""
from __future__ import annotations

import logging
import os
import secrets
import time
from threading import Lock
from datetime import UTC, datetime
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.database import SessionLocal, engine, running_on_render
from src.app.telegram import client
from src.app.telegram.crypto import decrypt_token, encrypt_token, hash_secret, redact, secrets_match
from src.app.telegram.models import TelegramConfig, TelegramIntegration, TelegramUpdate
from src.app.tenancy.context import TenantContext, current_tenant, tenant_context
from src.app.tenancy.models import Tenant
from src.app.tenancy.slugs import normalize_slug
from src.app.tenancy.session import bind_registry_session, bind_request_session

log = logging.getLogger(__name__)
MAX_UPDATE_BYTES = 256 * 1024
TOKEN_PATTERN_MIN = 30
ALLOWED_UPDATE_TYPES = frozenset(client.ALLOWED_UPDATES)
RATE_WINDOW_SECONDS = 10
RATE_LIMIT = 30
_rate = {}
_rate_lock = Lock()


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def webhook_origin() -> str:
    if running_on_render():
        tenant = current_tenant()
        if tenant is None or normalize_slug(tenant.slug) != tenant.slug:
            raise HTTPException(400, "Tenant is required")
        # The production host is derived exclusively from the trusted tenant.
        # A legacy process-wide override must not send every church to the apex.
        return f"https://{tenant.slug}.flocki.cloud/api"
    override = os.getenv("FLOCKI_TELEGRAM_WEBHOOK_ORIGIN", "").rstrip("/")
    if override:
        return override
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


def _config(db: Session, *, lock=False) -> TelegramConfig | None:
    query = select(TelegramConfig).limit(1)
    if lock:
        query = query.with_for_update()
    return db.scalar(query)


def _require_config(db: Session, *, lock=False) -> TelegramConfig:
    config = _config(db, lock=lock)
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


def _discard_pending_updates(db):
    db.execute(update(TelegramUpdate).where(
        TelegramUpdate.status.in_(("pending", "processing"))
    ).values(status="ignored", payload={}, processed_at=_now()))


def _lifecycle_lock(db):
    # Rare management operations only. A transaction lock serialises bot ownership
    # and webhook changes across API processes and across tenants.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(4671942502)"))


def connect(db: Session, actor, token: str, *, replace_webhook=False, rotate=False):
    _reject_demo()
    token = (token or "").strip()
    if len(token) < TOKEN_PATTERN_MIN or ":" not in token:
        raise HTTPException(422, "Enter a BotFather token")
    tenant = current_tenant()
    if tenant is None:
        raise HTTPException(400, "Tenant is required")
    # Validate local encryption before touching an external webhook.
    encrypted = encrypt_token(token)
    actor_id = getattr(actor, "id", None)
    db, released = _release_if_request(db)
    try:
        me = _inspect_bot(token)
        bot_id = int(me["id"])
        db = _reopen_if_released(db, released)
        _lifecycle_lock(db)
        config = _config(db, lock=True)
        if rotate and (not config or not config.token_encrypted):
            raise HTTPException(409, "Connect Telegram first")
        if config and config.token_encrypted and config.bot_id != bot_id:
            raise HTTPException(409, "Disconnect the existing bot before connecting a different bot")
        if _bot_taken(db, bot_id, tenant.id):
            raise HTTPException(409, "This Telegram bot is already connected to another church")
        # Preserve the same dedupe namespace for a rotation of the same bot only.
        integration_id = config.integration_id if config and config.bot_id == bot_id else uuid4()
        url = webhook_url(integration_id)
        _foreign_webhook(token, url, replace_webhook)
        secret = secrets.token_urlsafe(32)
        now = _now()
        version = (config.config_version + 1) if config else 1
        keep_enabled = bool(rotate and config and config.enabled)
        if config is None:
            config = TelegramConfig(integration_id=integration_id, created_by=actor_id,
                                    created_at=now)
            db.add(config)
        config.integration_id = integration_id
        config.bot_id = bot_id
        config.bot_username = me.get("username")
        config.bot_display_name = me.get("first_name")
        config.token_encrypted = encrypted
        config.enabled = False
        config.status = "connecting"
        config.webhook_registered_at = None
        config.webhook_url = url
        config.last_error = None
        config.config_version = version
        config.updated_by = actor_id
        config.updated_at = now
        _save_registry(db, tenant_id=tenant.id, integration_id=integration_id, bot_id=bot_id,
                       secret_hash=hash_secret(secret), enabled=False, version=version)
        from src.app.telegram.linking import invalidate_outstanding
        invalidate_outstanding(db, reason="reconnect")
        _discard_pending_updates(db)
        # Durable reservation before the remote call: a crash cannot leave an
        # unowned bot or a supposedly healthy configuration with a wrong secret.
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            raise HTTPException(409, "This Telegram bot is already connected to another church") from None
        _lifecycle_lock(db)
        config = _config(db, lock=True)
        if not config or (config.integration_id, config.config_version, config.status) != (integration_id, version, "connecting"):
            raise HTTPException(409, "Telegram configuration changed; try again")
        try:
            _register_webhook(token, url, secret)
        except Exception:
            config.status = "error"
            config.last_error = "Webhook registration failed; reconnect to repair"
            db.commit()
            raise HTTPException(503, "Telegram webhook registration failed; reconnect to repair") from None
        config.enabled = keep_enabled
        config.status = "connected"
        config.verified_at = _now()
        config.webhook_registered_at = _now()
        config.last_error = None
        registry = db.get(TelegramIntegration, integration_id)
        registry.enabled = keep_enabled
        db.commit()
        return public_status(config, manage=True)
    finally:
        if db is not None:
            if db.in_transaction():
                db.rollback()
            if released:
                db.close()


def verify(db: Session, actor):
    _reject_demo()
    actor_id = getattr(actor, "id", None)
    config = _require_config(db)
    if not config.webhook_registered_at:
        raise HTTPException(409, "Reconnect to finish webhook registration")
    blob = config.token_encrypted
    version = config.config_version
    bot_id = config.bot_id
    saved_url = config.webhook_url or ""
    integration_id = config.integration_id
    expected_url = webhook_url(integration_id)
    db, released = _release_if_request(db)
    try:
        token = decrypt_token(blob)
        me = _inspect_bot(token)
        info = client.call(token, "getWebhookInfo") or {}
    except Exception:
        if released:
            db = _reopen_if_released(None, True)
            db.close()
        raise
    db = _reopen_if_released(db, released)
    try:
        _lifecycle_lock(db)
        config = _require_config(db, lock=True)
        if (config.config_version != version or config.token_encrypted != blob
                or config.integration_id != integration_id or config.webhook_url != saved_url):
            raise HTTPException(409, "Telegram configuration changed; try again")
        if int(me["id"]) != bot_id:
            raise HTTPException(409, "Connected bot identity changed")
        tenant = current_tenant()
        registry = db.get(TelegramIntegration, integration_id)
        if (tenant is None or registry is None or registry.tenant_id != tenant.id
                or registry.bot_id != bot_id or registry.config_version != version):
            raise HTTPException(409, "Telegram integration ownership changed")
        # A URL-only migration is not a reconnect: keep the bot, generation,
        # links, callbacks, pending local updates and delivery preference intact.
        # Telegram stores the old secret but does not return it. Rotate the
        # hash with the new URL in this transaction, without dropping updates.
        if saved_url != expected_url and config.webhook_registered_at:
            # Recheck under the lifecycle lock; never replace a foreign webhook.
            info = client.call(token, "getWebhookInfo") or {}
            current_url = (info.get("url") or "").strip()
            if current_url in {saved_url, expected_url, ""}:
                secret = secrets.token_urlsafe(32)
                try:
                    _register_webhook(token, expected_url, secret)
                except Exception:
                    # Remote may have changed even on timeout. Keep saved URL
                    # and old hash; retry Verify can safely repair either URL.
                    config.status = "error"
                    config.last_error = "Webhook URL migration failed; verify again"
                    db.commit()
                    raise HTTPException(503, "Telegram webhook migration failed; verify again") from None
                registry.secret_hash = hash_secret(secret)
                registry.updated_at = _now()
                config.webhook_url = expected_url
                config.webhook_registered_at = _now()
                info = {"url": expected_url}
        if (info.get("url") or "") != expected_url or config.webhook_url != expected_url:
            config.last_error = "Webhook URL does not match this church"
            config.status = "error"
            db.commit()
            raise HTTPException(409, "Webhook URL does not match this church")
        config.bot_username = me.get("username")
        config.bot_display_name = me.get("first_name")
        config.verified_at = _now()
        config.status = "connected"
        config.last_error = None
        config.updated_by = actor_id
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
    _lifecycle_lock(db)
    config = _require_config(db, lock=True)
    tenant = current_tenant()
    registry = db.scalar(select(TelegramIntegration).where(TelegramIntegration.tenant_id == tenant.id))
    if enabled and (not registry or not config.webhook_registered_at or config.status != "connected"):
        raise HTTPException(409, "Verify the Telegram webhook before enabling")
    # Fence ingress that resolved the registry before a pause, even if it
    # arrives after the integration has already been re-enabled.
    if not enabled and config.enabled:
        config.config_version += 1
    config.enabled = enabled
    config.updated_by = getattr(actor, "id", None)
    config.updated_at = _now()
    if registry:
        registry.enabled = enabled
        registry.config_version = config.config_version
        registry.updated_at = _now()
    if not enabled:
        from src.app.telegram.linking import invalidate_outstanding
        invalidate_outstanding(db, reason="disable")
        _discard_pending_updates(db)
    db.commit()
    return public_status(config, manage=True)


def disconnect(db: Session, actor):
    _reject_demo()
    _lifecycle_lock(db)
    config = _config(db, lock=True)
    tenant = current_tenant()
    if not config or not config.token_encrypted:
        return public_status(config, manage=True)
    actor_id = getattr(actor, "id", None)
    blob, expected_url = config.token_encrypted, config.webhook_url or ""
    registry = db.scalar(select(TelegramIntegration).where(TelegramIntegration.tenant_id == tenant.id))
    # Pause and retain ownership before the external deletion. If the process
    # crashes or Telegram times out, the bot is still reserved and the UI
    # explicitly shows that it needs recovery, not a healthy connection.
    config.enabled = False
    config.status = "error"
    config.last_error = "Disconnect incomplete; retry disconnect or reconnect"
    config.webhook_registered_at = None
    config.config_version = (config.config_version or 1) + 1
    config.updated_by = actor_id
    version, integration_id = config.config_version, config.integration_id
    if registry:
        registry.enabled = False
        registry.config_version = version
    from src.app.telegram.linking import invalidate_outstanding
    invalidate_outstanding(db, reason="disconnect")
    _discard_pending_updates(db)
    db.commit()
    _lifecycle_lock(db)
    config = _config(db, lock=True)
    if not config or (config.integration_id, config.config_version) != (integration_id, version):
        raise HTTPException(409, "Telegram configuration changed; try again")
    try:
        info = client.call(decrypt_token(blob), "getWebhookInfo") or {}
        current = (info.get("url") or "").strip()
        if current and current == expected_url:
            client.call(decrypt_token(blob), "deleteWebhook", drop_pending_updates=False)
        elif current:
            log.info("Leaving foreign Telegram webhook in place")
    except HTTPException:
        db.rollback()
        raise HTTPException(503, "Telegram webhook could not be removed; retry disconnect") from None
    registry = db.get(TelegramIntegration, integration_id)
    if registry:
        db.delete(registry)
    config.token_encrypted = None
    config.enabled = False
    config.status = "disconnected"
    config.bot_id = None
    config.bot_username = None
    config.bot_display_name = None
    config.webhook_url = None
    config.webhook_registered_at = None
    config.last_error = None
    config.updated_by = actor_id
    config.updated_at = _now()
    invalidate_outstanding(db, reason="disconnect", drop_links=True, drop_maps=True)
    db.commit()
    return public_status(config, manage=True)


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
    with _rate_lock:
        now = time.monotonic()
        key = str(integration_id)
        if len(_rate) > 1000:
            for stale in [k for k, values in _rate.items() if not values or now - values[-1] >= RATE_WINDOW_SECONDS]:
                _rate.pop(stale, None)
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


def minimal_update(payload):
    """Keep only supported commands and action fields, not conversations."""
    update_id = payload["update_id"]
    def take(obj, keys):
        return {k: obj[k] for k in keys if k in obj} if isinstance(obj, dict) else {}
    def chat(obj):
        return take(obj, ("id", "type", "title", "is_forum"))
    def sender(obj):
        return take(obj, ("id", "is_bot", "username", "first_name", "last_name"))
    message = payload.get("message")
    if isinstance(message, dict):
        c = chat(message.get("chat"))
        text_value = message.get("text")
        command = text_value.strip().split(None, 1)[0].split("@", 1)[0].lower() if isinstance(text_value, str) and text_value.strip() else ""
        migration = bool(message.get("migrate_to_chat_id") or message.get("migrate_from_chat_id"))
        private = c.get("type") == "private" and command in {"/start", "/help", "/status", "/assignments", "/unlink", "/stop"}
        group = c.get("type") in {"group", "supergroup"} and command == "/map"
        if migration or private or group:
            fields = take(message, ("message_id", "message_thread_id", "migrate_to_chat_id", "migrate_from_chat_id"))
            fields.update(chat=c, **{"from": sender(message.get("from"))})
            if private or group:
                # Commands may carry only a bounded invitation, never arbitrary chat text.
                if command in {"/start", "/map"}:
                    # Preserve only a syntactically valid one-time token, not
                    # free text following a bot command.
                    from src.app.telegram.linking import TOKEN_ALPHABET
                    bits = text_value.strip().split(None, 1)
                    token = bits[1].strip() if len(bits) > 1 else ""
                    fields["text"] = command + (" " + token if 0 < len(token) <= 64 and
                                                all(c in TOKEN_ALPHABET for c in token) else "")
                else:
                    fields["text"] = command
            return {"update_id": update_id, "message": fields}
    callback = payload.get("callback_query")
    if isinstance(callback, dict) and isinstance(callback.get("data"), str):
        from src.app.telegram.linking import TOKEN_ALPHABET
        if not (0 < len(callback["data"]) <= 64 and all(c in TOKEN_ALPHABET for c in callback["data"])):
            return {"update_id": update_id}
        data = take(callback, ("id", "data"))
        data["from"] = sender(callback.get("from"))
        msg = callback.get("message") or {}
        data["message"] = {**take(msg, ("message_id",)), "chat": chat(msg.get("chat"))}
        return {"update_id": update_id, "callback_query": data}
    member = payload.get("my_chat_member")
    if isinstance(member, dict):
        new = member.get("new_chat_member") or {}
        return {"update_id": update_id, "my_chat_member": {
            "chat": chat(member.get("chat")),
            "new_chat_member": {**take(new, ("status", "can_send_messages")), "user": sender(new.get("user"))},
        }}
    return {"update_id": update_id}


def persist_update(db: Session, integration, payload: dict):
    update_id = payload.get("update_id")
    if type(update_id) is not int:
        raise HTTPException(422, "Invalid update")
    tenant = integration["tenant"]
    clean = minimal_update(payload)
    allowed = any(key in clean for key in ALLOWED_UPDATE_TYPES)
    current = _config(db, lock=True)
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
                          config_version=integration["config_version"],
                          payload=clean if enabled else {"update_id": update_id}, status=status,
                          processed_at=_now() if not enabled else None))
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
