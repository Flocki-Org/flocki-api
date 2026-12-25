"""PostgreSQL isolation for Telegram configuration and inbound updates."""
from __future__ import annotations

import os
from uuid import UUID

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.telegram.linking import consume_challenge
from src.app.domain_events.models import Delivery, DomainEvent
from src.app.people.models.database.models import Person
from src.app.telegram import delivery
from src.app.telegram.models import (
    TelegramChallenge,
    TelegramConfig,
    TelegramIntegration,
    TelegramPersonLink,
    TelegramUpdate,
)
from src.app.users.models.database.models import User
from src.app.telegram.service import _now
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.migrate import apply_tenant_isolation
from src.app.tenancy.session import bind_registry_session, bind_request_session

pytestmark = pytest.mark.skipif(
    os.getenv("FLOCKI_SKIP_PG_ISOLATION") == "1" and os.getenv("CI") != "true",
    reason="PostgreSQL isolation tests skipped",
)


def _admin_url():
    return os.getenv(
        "FLOCKI_TENANT_TEST_DATABASE_URL",
        "postgresql+psycopg2://postgres@127.0.0.1:5433/postgres",
    )


@pytest.fixture(scope="module")
def pg_engine():
    import_all_models()
    admin = create_engine(_admin_url(), isolation_level="AUTOCOMMIT")
    db_name = "flocki_telegram_isolation"
    try:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
            connection.execute(text(f"CREATE DATABASE {db_name}"))
    except Exception as exc:
        if os.getenv("CI") == "true":
            raise
        pytest.skip(f"PostgreSQL is required for Telegram isolation tests: {exc}")
    url = _admin_url().rsplit("/", 1)[0] + f"/{db_name}"
    engine = create_engine(url)
    with engine.begin() as connection:
        Base.metadata.create_all(bind=connection)
        apply_tenant_isolation(connection)
    yield engine
    engine.dispose()
    with admin.connect() as connection:
        connection.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            "WHERE datname = :name AND pid <> pg_backend_pid()"
        ), {"name": db_name})
        connection.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
    admin.dispose()


def _city():
    return TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")


def _other():
    return TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")


def test_telegram_rows_are_invisible_across_tenants(pg_engine):
    city, other = _city(), _other()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            db.add(TelegramConfig(integration_id=city.id, bot_id=11, status="connected",
                                  token_encrypted="cipher", enabled=False))
            db.add(TelegramUpdate(integration_id=city.id, update_id=1, payload={"update_id": 1}, status="pending"))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(TelegramConfig)) is None
            assert db.scalar(select(TelegramUpdate)) is None
            db.add(TelegramConfig(integration_id=other.id, bot_id=22, status="connected",
                                  token_encrypted="other", enabled=False))
            db.commit()
    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
        assert connection.scalar(text("SELECT COUNT(*) FROM telegram_config")) == 1
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        assert connection.scalar(text("SELECT bot_id FROM telegram_config")) == 22


def test_person_links_and_challenges_are_invisible_across_tenants(pg_engine):
    city, other = _city(), _other()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            now = _now()
            db.add(TelegramPersonLink(person_id=1, telegram_user_id=501, private_chat_id=501, state="pending",
                                      notify=False, created_at=now, updated_at=now))
            db.add(TelegramChallenge(token_hash="city-hash", purpose="link", person_id=1, bot_id=11,
                                     expires_at=now, created_at=now))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(TelegramPersonLink)) is None
            assert db.scalar(select(TelegramChallenge)) is None
            now = _now()
            db.add(TelegramPersonLink(person_id=1, telegram_user_id=501, private_chat_id=501, state="pending",
                                      notify=False, created_at=now, updated_at=now))
            db.commit()
    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
        assert connection.scalar(text("SELECT COUNT(*) FROM telegram_person_links")) == 1
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        assert connection.scalar(text("SELECT COUNT(*) FROM telegram_person_links")) == 1


def test_telegram_deliveries_are_invisible_across_tenants(pg_engine):
    from src.app.domain_events.registry import seed_catalogue

    city, other = _city(), _other()
    with Session(pg_engine) as db:
        seed_catalogue(db)
        db.commit()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            event = DomainEvent(event_type="person.created", entity_id=1)
            db.add(event)
            db.flush()
            db.add(Delivery(event_id=event.id, target_kind="telegram_dm", target_id="1", status="pending"))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(Delivery).where(Delivery.target_kind == "telegram_dm")) is None
            event = DomainEvent(event_type="person.created", entity_id=1)
            db.add(event)
            db.flush()
            db.add(Delivery(event_id=event.id, target_kind="telegram_chat", target_id="1", status="blocked",
                            last_error="telegram group mapping is missing"))
            db.commit()
    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
        assert connection.scalar(text(
            "SELECT COUNT(*) FROM domain_notification_deliveries WHERE target_kind = 'telegram_dm'"
        )) == 1
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        assert connection.scalar(text(
            "SELECT target_kind FROM domain_notification_deliveries WHERE target_kind LIKE 'telegram_%'"
        )) == "telegram_chat"


def test_same_telegram_user_in_two_churches_stays_isolated(pg_engine):
    city, other = _city(), _other()
    stamp = _now()

    def seed(tenant, token, bot_id, person_id, first_name):
        with tenant_context(tenant):
            with Session(pg_engine) as db:
                bind_request_session(db)
                person = db.get(Person, person_id)
                if person is None:
                    person = Person(id=person_id, first_name=first_name)
                    db.add(person)
                    db.flush()
                config = db.scalar(select(TelegramConfig))
                if config is None:
                    db.add(TelegramConfig(
                        integration_id=tenant.id, bot_id=bot_id, bot_username=f"bot{bot_id}",
                        token_encrypted=token, enabled=True, status="connected",
                        config_version=1, created_at=stamp, updated_at=stamp,
                    ))
                else:
                    config.token_encrypted = token
                    config.enabled = True
                    config.status = "connected"
                    config.bot_id = bot_id
                db.add(TelegramPersonLink(
                    person_id=person.id, telegram_user_id=777, private_chat_id=777,
                    state="active", notify=True, created_at=stamp, updated_at=stamp,
                ))
                db.commit()
                assert db.scalar(select(User).where(User.person_id == person.id)) is None
                return person.id

    city_person = seed(city, "city-cipher", 11, 101, "CityLinked")
    other_person = seed(other, "other-cipher", 22, 201, "OtherLinked")
    event = DomainEvent(event_type="person.created", entity_id=1)

    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            destination, reason = delivery.dm_destination(db, city_person, event)
            assert reason is None
            assert destination["token"] == "city-cipher"
            assert destination["chat_id"] == 777
            assert destination["user_id"] == 777
            assert destination["person_id"] == city_person
            assert db.scalar(select(Person).where(Person.id == other_person)) is None
            assert db.scalar(select(TelegramPersonLink).where(
                TelegramPersonLink.person_id == other_person)) is None
            missing, missing_reason = delivery.dm_destination(db, other_person, event)
            assert missing is None and missing_reason

    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            destination, reason = delivery.dm_destination(db, other_person, event)
            assert reason is None
            assert destination["token"] == "other-cipher"
            assert destination["chat_id"] == 777
            assert destination["user_id"] == 777
            assert destination["person_id"] == other_person
            assert db.scalar(select(Person).where(Person.id == city_person)) is None
            missing, missing_reason = delivery.dm_destination(db, city_person, event)
            assert missing is None and missing_reason

    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
        assert connection.scalar(text(
            "SELECT COUNT(*) FROM telegram_person_links WHERE telegram_user_id = 777"
        )) == 1
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        assert connection.scalar(text(
            "SELECT COUNT(*) FROM telegram_person_links WHERE telegram_user_id = 777"
        )) == 1


def test_registry_lookup_works_without_tenant_and_hides_tokens(pg_engine):
    city = _city()
    integration_id = city.id
    with pg_engine.begin() as connection:
        connection.execute(text("DELETE FROM telegram_updates"))
        connection.execute(text("DELETE FROM telegram_config"))
        connection.execute(text("DELETE FROM telegram_integrations"))
        connection.execute(text(
            "INSERT INTO telegram_integrations (id, tenant_id, provider, bot_id, secret_hash, enabled, config_version, created_at, updated_at) "
            "VALUES (:id, :tenant, 'telegram', 11, 'abc123', false, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ), {"id": integration_id, "tenant": CITYCHURCH_ID})
        connection.execute(text(
            "INSERT INTO telegram_config (tenant_id, integration_id, bot_id, token_encrypted, enabled, status, config_version, created_at, updated_at) "
            "VALUES (:tenant, :id, 11, 'cipher-text', false, 'connected', 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ), {"tenant": CITYCHURCH_ID, "id": integration_id})
    with Session(pg_engine) as db:
        bind_registry_session(db)
        row = db.get(TelegramIntegration, integration_id)
        assert row is not None
        assert row.bot_id == 11
        assert "cipher" not in (row.secret_hash or "")
        assert db.scalar(select(TelegramConfig)) is None


def test_bot_id_is_globally_unique(pg_engine):
    with pg_engine.begin() as connection:
        connection.execute(text("DELETE FROM telegram_updates"))
        connection.execute(text("DELETE FROM telegram_config"))
        connection.execute(text("DELETE FROM telegram_integrations"))
        connection.execute(text(
            "INSERT INTO telegram_integrations (id, tenant_id, provider, bot_id, secret_hash, enabled, config_version, created_at, updated_at) "
            "VALUES (:id, :tenant, 'telegram', 99, 'abc', false, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ), {"id": CITYCHURCH_ID, "tenant": CITYCHURCH_ID})
        with pytest.raises(Exception):
            connection.execute(text(
                "INSERT INTO telegram_integrations (id, tenant_id, provider, bot_id, secret_hash, enabled, config_version, created_at, updated_at) "
                "VALUES (:id, :tenant, 'telegram', 99, 'def', false, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ), {"id": MIDRAND_ID, "tenant": MIDRAND_ID})


def test_concurrent_challenge_consumption_allows_only_one_winner(pg_engine):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import timedelta

    from fastapi import HTTPException

    from src.app.telegram.crypto import hash_secret

    city = _city()
    token = "concurrent-token-value"
    now = _now()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            db.add(TelegramChallenge(
                token_hash=hash_secret(token), purpose="link", person_id=1, bot_id=11, config_version=1,
                expires_at=now + timedelta(minutes=10), created_at=now,
            ))
            db.commit()

    def attempt():
        with tenant_context(city):
            with Session(pg_engine) as db:
                bind_request_session(db)
                try:
                    consume_challenge(db, token, purpose="link", bot_id=11, config_version=1)
                    db.commit()
                    return "won"
                except HTTPException:
                    db.rollback()
                    return "lost"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: attempt(), range(2)))
    assert sorted(results) == ["lost", "won"]


def test_concurrent_bot_ownership_is_reserved_before_webhook(pg_engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from types import SimpleNamespace
    from cryptography.fernet import Fernet
    from fastapi import HTTPException
    from src.app.telegram import client, service

    monkeypatch.setenv("FLOCKI_TELEGRAM_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_DEV_API_ORIGIN", "https://flocki.test")
    with pg_engine.begin() as conn:
        conn.execute(text("DELETE FROM telegram_config"))
        conn.execute(text("DELETE FROM telegram_integrations"))
    barrier = Barrier(2)
    guard = Lock()
    remote = {"url": "", "sets": 0}
    def fake(token, method, **payload):
        if method == "getMe":
            barrier.wait(timeout=10)
            return {"id": 998811, "is_bot": True, "username": "testbot"}
        with guard:
            if method == "getWebhookInfo":
                return {"url": remote["url"]}
            if method == "setWebhook":
                remote["url"] = payload["url"]
                remote["sets"] += 1
                return True
        raise AssertionError(method)
    monkeypatch.setattr(client, "call", fake)
    def connect(tenant):
        with tenant_context(tenant), Session(pg_engine) as db:
            bind_request_session(db)
            try:
                return service.connect(db, SimpleNamespace(id=1), "998811:fixturexxxxxxxxxxxxxxxxxxxxxxxx")
            except HTTPException as exc:
                return exc.status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(connect, (_city(), _other())))
    assert 409 in outcomes
    assert len([result for result in outcomes if isinstance(result, dict)]) == 1
    assert remote["sets"] == 1
    with pg_engine.connect() as conn:
        registry = conn.execute(text("SELECT id, bot_id FROM telegram_integrations")).one()
        assert registry.bot_id == 998811
        assert remote["url"].endswith(str(registry.id))


def test_mapping_preflight_claim_releases_database_and_is_not_reprocessed(pg_engine, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from src.app.telegram import mapping, processor
    city = _city()
    with tenant_context(city), Session(pg_engine) as db:
        bind_request_session(db)
        db.execute(text("DELETE FROM telegram_updates"))
        db.execute(text("DELETE FROM telegram_config"))
        db.add(TelegramConfig(integration_id=city.id, bot_id=11, token_encrypted="cipher",
                              enabled=True, status="connected", config_version=2))
        db.add(TelegramUpdate(integration_id=city.id, config_version=2, update_id=202,
                              payload={"message": {"text": "/map token", "chat": {"id": -100, "type": "group"},
                                                   "from": {"id": 5}}}, status="pending"))
        db.commit()
    entered, release = Event(), Event()
    calls = []
    def verify(*args):
        calls.append(args)
        entered.set()
        assert release.wait(10)
    monkeypatch.setattr(mapping, "_verify_admin_and_bot", verify)
    monkeypatch.setattr(processor, "_reply", lambda *_: None)
    def process():
        with tenant_context(city), Session(pg_engine) as db:
            bind_request_session(db)
            return processor.process_pending(db)
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(process)
        assert entered.wait(10)
        try:
            assert pool.submit(process).result(timeout=5) == 0
        finally:
            release.set()
        assert first.result(timeout=10) == 1
    assert len(calls) == 1
    with tenant_context(city), Session(pg_engine) as db:
        bind_request_session(db)
        row = db.scalar(select(TelegramUpdate))
        assert row.status == "processed" and row.payload == {}
