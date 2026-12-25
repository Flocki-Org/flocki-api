"""Telegram configuration, webhook secrets and redaction."""
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.telegram import client, crypto, service
from src.app.telegram.models import TelegramConfig, TelegramIntegration, TelegramUpdate
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")
TOKEN = "123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
OTHER_TOKEN = "987654321:AAHyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy"
ACTOR = SimpleNamespace(id=1)


@pytest.fixture
def db(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TELEGRAM_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_DEV_API_ORIGIN", "https://flocki.test")
    calls = []

    def fake(token, method, **payload):
        calls.append((method, payload, token))
        if method == "getMe":
            bot_id = 11 if token == TOKEN else 22
            return {"id": bot_id, "is_bot": True, "username": f"bot{bot_id}", "first_name": "Church"}
        if method == "getWebhookInfo":
            return {"url": fake.webhook}
        if method == "setWebhook":
            fake.webhook = payload["url"]
            fake.secret = payload["secret_token"]
            return True
        if method == "deleteWebhook":
            fake.webhook = ""
            return True
        if method == "sendMessage":
            return {"message_id": 1}
        raise AssertionError(method)

    fake.webhook = ""
    fake.secret = ""
    monkeypatch.setattr(client, "call", fake)
    with Session(engine) as session:
        session.add_all([
            Tenant(id=CITY.id, slug=CITY.slug, status="active"),
            Tenant(id=OTHER.id, slug=OTHER.slug, status="active"),
        ])
        session.commit()
        session.calls = calls
        session.fake = fake
        yield session
    engine.dispose()


def test_connect_stays_disabled_and_hides_secrets(db):
    with tenant_context(CITY):
        result = service.connect(db, ACTOR, TOKEN)
    assert result["configured"] is True
    assert result["enabled"] is False
    assert result["bot_username"] == "bot11"
    dumped = str(result)
    assert TOKEN not in dumped
    assert db.fake.secret not in dumped
    config = db.scalar(select(TelegramConfig))
    assert TOKEN not in (config.token_encrypted or "")
    registry = db.scalar(select(TelegramIntegration))
    assert registry.bot_id == 11
    assert registry.enabled is False
    assert TOKEN not in str(registry.secret_hash)


def test_second_tenant_cannot_take_the_same_bot(db):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
    with tenant_context(OTHER):
        with pytest.raises(HTTPException) as error:
            service.connect(db, ACTOR, TOKEN)
        assert error.value.status_code == 409


def test_foreign_webhook_requires_explicit_replace(db):
    db.fake.webhook = "https://elsewhere.example/hook"
    with tenant_context(CITY):
        with pytest.raises(HTTPException) as error:
            service.connect(db, ACTOR, TOKEN)
        assert error.value.status_code == 409
        assert error.value.detail["code"] == "foreign_webhook"
        result = service.connect(db, ACTOR, TOKEN, replace_webhook=True)
        assert result["configured"] is True


def test_enable_disable_disconnect_and_foreign_webhook_is_kept(db):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        enabled = service.set_enabled(db, ACTOR, True)
        assert enabled["enabled"] is True
        disabled = service.set_enabled(db, ACTOR, False)
        assert disabled["enabled"] is False
        db.fake.webhook = "https://elsewhere.example/hook"
        service.disconnect(db, ACTOR)
        assert db.fake.webhook == "https://elsewhere.example/hook"
        assert service.public_status(service._config(db), manage=True)["configured"] is False
        assert db.scalar(select(TelegramIntegration)) is None


def test_rotate_keeps_enabled_and_replaces_secret(db):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.set_enabled(db, ACTOR, True)
        old_secret = db.fake.secret
        rotated = service.connect(db, ACTOR, TOKEN, rotate=True)
        assert rotated["enabled"] is True
        assert db.fake.secret != old_secret
        registry = db.scalar(select(TelegramIntegration))
        found = {
            "id": registry.id,
            "tenant": CITY,
            "secret_hash": registry.secret_hash,
            "enabled": True,
            "config_version": registry.config_version,
            "bot_id": 11,
        }
        with pytest.raises(HTTPException) as bad:
            service.accept_update(found, old_secret, {"update_id": 3, "message": {}}, db)
        assert bad.value.status_code == 403
        accepted = service.accept_update(found, db.fake.secret, {"update_id": 3, "message": {}}, db)
        assert accepted == {"ok": True, "duplicate": False}


def test_disabled_updates_are_stored_ignored(db):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        integration = db.scalar(select(TelegramIntegration))
        found = {
            "id": integration.id,
            "tenant": CITY,
            "secret_hash": integration.secret_hash,
            "enabled": False,
            "config_version": integration.config_version,
            "bot_id": 11,
        }
        result = service.accept_update(found, db.fake.secret, {"update_id": 9, "message": {}}, db)
        assert result == {"ok": True, "duplicate": False}
        row = db.scalar(select(TelegramUpdate))
        assert row.status == "ignored"


def test_webhook_secret_dedupe_and_forged_payload_tenant(db):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.set_enabled(db, ACTOR, True)
        integration = db.scalar(select(TelegramIntegration))
        found = {
            "id": integration.id,
            "tenant": CITY,
            "secret_hash": integration.secret_hash,
            "enabled": True,
            "config_version": integration.config_version,
            "bot_id": 11,
        }
    with pytest.raises(HTTPException) as bad:
        service.accept_update(found, "wrong-secret", {"update_id": 1, "message": {}})
    assert bad.value.status_code == 403
    with tenant_context(CITY):
        first = service.accept_update(found, db.fake.secret, {"update_id": 7, "tenant_id": MIDRAND_ID, "message": {}}, db)
        assert "tenant_id" not in db.scalar(select(TelegramUpdate)).payload
        second = service.accept_update(found, db.fake.secret, {"update_id": 7, "message": {"text": "again"}}, db)
        assert first == {"ok": True, "duplicate": False}
        assert second == {"ok": True, "duplicate": True}
        rows = list(db.scalars(select(TelegramUpdate)))
        assert len(rows) == 1
        assert rows[0].update_id == 7
        assert rows[0].payload["update_id"] == 7
    with tenant_context(OTHER):
        assert [row for row in db.scalars(select(TelegramUpdate)) if row.integration_id != found["id"]] == []


def test_redact_removes_tokens_and_bot_urls():
    text = crypto.redact(f"failed https://api.telegram.org/bot{TOKEN}/getMe {TOKEN}")
    assert TOKEN not in text
    assert "bot[redacted]" in text


def test_connect_logs_never_include_token(db, caplog):
    caplog.set_level("DEBUG")
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.verify(db, ACTOR)
        service.set_enabled(db, ACTOR, True)
        service.send_test(db, 42)
    joined = " ".join(record.getMessage() for record in caplog.records)
    assert TOKEN not in joined
    assert "api.telegram.org/bot" not in joined


def test_invalid_encryption_never_changes_webhook(db, monkeypatch):
    monkeypatch.setenv("FLOCKI_TELEGRAM_KEY", "x" * 40)
    with tenant_context(CITY), pytest.raises(HTTPException):
        service.connect(db, ACTOR, TOKEN)
    assert not any(method == "setWebhook" for method, _, _ in db.calls)
    assert db.scalar(select(TelegramIntegration)) is None


def test_registration_failure_keeps_reserved_bot_and_disables(db, monkeypatch):
    original = client.call
    def broken(token, method, **payload):
        if method == "setWebhook":
            original(token, method, **payload)
            raise HTTPException(503, "Timeout")
        return original(token, method, **payload)
    monkeypatch.setattr(client, "call", broken)
    with tenant_context(CITY), pytest.raises(HTTPException):
        service.connect(db, ACTOR, TOKEN)
    assert db.scalar(select(TelegramIntegration)).bot_id == 11
    config = db.scalar(select(TelegramConfig))
    assert config.status == "error" and not config.enabled
    with tenant_context(OTHER), pytest.raises(HTTPException) as exc:
        service.connect(db, ACTOR, TOKEN)
    assert exc.value.status_code == 409
    monkeypatch.setattr(client, "call", original)
    with tenant_context(CITY):
        assert service.connect(db, ACTOR, TOKEN)["status"] == "connected"

def test_failed_disconnect_retains_disabled_ownership(db, monkeypatch):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.set_enabled(db, ACTOR, True)
    original = client.call
    def broken(token, method, **payload):
        if method == "deleteWebhook":
            raise HTTPException(503, "Timeout")
        return original(token, method, **payload)
    monkeypatch.setattr(client, "call", broken)
    with tenant_context(CITY), pytest.raises(HTTPException):
        service.disconnect(db, ACTOR)
    assert db.scalar(select(TelegramIntegration)).bot_id == 11
    config = db.scalar(select(TelegramConfig))
    assert not config.enabled and config.status == "error"
    monkeypatch.setattr(client, "call", original)
    with tenant_context(CITY):
        assert not service.disconnect(db, ACTOR)["configured"]
    assert db.scalar(select(TelegramIntegration)) is None

def test_ingress_resolved_before_disable_does_not_run_after_reenable(db):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.set_enabled(db, ACTOR, True)
        row = db.scalar(select(TelegramIntegration))
        before_pause = {
            "id": row.id, "tenant": CITY, "secret_hash": row.secret_hash,
            "enabled": True, "config_version": row.config_version, "bot_id": row.bot_id,
        }
        service.set_enabled(db, ACTOR, False)
        service.set_enabled(db, ACTOR, True)
        service.accept_update(before_pause, db.fake.secret, {
            "update_id": 84, "message": {"chat": {"type": "private", "id": 5},
                                         "from": {"id": 5}, "text": "/status"},
        }, db)
        update = db.scalar(select(TelegramUpdate))
        assert update.status == "ignored" and "message" not in update.payload


def test_production_webhook_uses_trusted_tenant_not_apex_override(db, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("FLOCKI_TELEGRAM_WEBHOOK_ORIGIN", "https://flocki.cloud/api")
    key = uuid4()
    for tenant in (CITY, OTHER):
        with tenant_context(tenant):
            assert service.webhook_url(key) == f"https://{tenant.slug}.flocki.cloud/api/webhooks/telegram/{key}"
    from src.app.tenancy.context import set_tenant, reset_tenant
    token = set_tenant(None)
    try:
        with pytest.raises(HTTPException):
            service.webhook_url(key)
    finally:
        reset_tenant(token)


def test_verify_migrates_legacy_url_without_dropping_updates(db, monkeypatch):
    monkeypatch.setenv("FLOCKI_TELEGRAM_WEBHOOK_ORIGIN", "https://flocki.cloud/api")
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.set_enabled(db, ACTOR, True)
        config = service._config(db)
        key, version, blob = config.integration_id, config.config_version, config.token_encrypted
        registry = db.get(TelegramIntegration, key)
        old_secret = db.fake.secret
        found = dict(id=key, tenant=CITY, secret_hash=registry.secret_hash,
                     enabled=True, config_version=version, bot_id=11)
        service.accept_update(found, old_secret, {"update_id": 129, "message": {
            "text": "/help", "chat": {"id": 1, "type": "private"}}}, db)
        monkeypatch.setenv("RENDER", "true")
        result = service.verify(db, ACTOR)
        assert result["webhook_url"] == f"https://citychurch.flocki.cloud/api/webhooks/telegram/{key}"
        assert result["enabled"] is True and result["config_version"] == version
        config = service._config(db)
        assert config.token_encrypted == blob and config.integration_id == key
        assert db.get(TelegramIntegration, key).secret_hash == crypto.hash_secret(db.fake.secret)
        assert db.fake.secret != old_secret
        assert db.scalar(select(TelegramUpdate)).status == "pending"
        payload = [p for method, p, _ in db.calls if method == "setWebhook"][-1]
        assert payload["drop_pending_updates"] is False
        count = len([method for method, _, _ in db.calls if method == "setWebhook"])
        service.verify(db, ACTOR)
        assert len([method for method, _, _ in db.calls if method == "setWebhook"]) == count


def test_verify_does_not_overwrite_foreign_webhook(db, monkeypatch):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        db.fake.webhook = "https://another-service.example/hook"
        monkeypatch.setenv("RENDER", "true")
        with pytest.raises(HTTPException) as exc:
            service.verify(db, ACTOR)
        assert exc.value.status_code == 409
        assert db.fake.webhook == "https://another-service.example/hook"
        assert sum(method == "setWebhook" for method, _, _ in db.calls) == 1


def test_verify_retries_interrupted_url_migration(db, monkeypatch):
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN)
        service.set_enabled(db, ACTOR, True)
        old_url = service._config(db).webhook_url
        monkeypatch.setenv("RENDER", "true")
        original = client.call

        def interrupted(token, method, **payload):
            result = original(token, method, **payload)
            if method == "setWebhook":
                raise HTTPException(503, "Timeout")
            return result

        monkeypatch.setattr(client, "call", interrupted)
        with pytest.raises(HTTPException) as exc:
            service.verify(db, ACTOR)
        assert exc.value.status_code == 503
        assert service._config(db).webhook_url == old_url
        assert service._config(db).status == "error"
        monkeypatch.setattr(client, "call", original)
        assert service.verify(db, ACTOR)["enabled"] is True
        assert service._config(db).webhook_url.startswith("https://citychurch.flocki.cloud/api/")
