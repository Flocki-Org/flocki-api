"""PostgreSQL locking, lease expiry and tenant reset for durable deliveries."""

from __future__ import annotations

import asyncio
import os
from datetime import timedelta
from uuid import UUID

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from src.app.domain_events import dispatch, outbox
from src.app.domain_events.models import Delivery, DomainEvent
from src.app.domain_events.registry import seed_catalogue
from src.app.model_registry import import_all_models
from src.app.notifications.models import now
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.migrate import apply_tenant_isolation
from src.app.tenancy.session import bind_request_session, reset_connection_scope

pytestmark = pytest.mark.skipif(
    os.getenv("FLOCKI_SKIP_PG_ISOLATION") == "1" and os.getenv("CI") != "true",
    reason="PostgreSQL outbox tests skipped",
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
    db_name = "flocki_outbox_leases"
    try:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
            connection.execute(text(f"CREATE DATABASE {db_name}"))
    except Exception as exc:
        if os.getenv("CI") == "true":
            raise
        pytest.skip(f"PostgreSQL is required for outbox lease tests: {exc}")
    url = _admin_url().rsplit("/", 1)[0] + f"/{db_name}"
    engine = create_engine(url)
    from src.app.database import Base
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


def _midrand():
    return TenantContext(UUID(MIDRAND_ID), "midrandchapel", "pending_setup")


def _seed_delivery(engine, tenant, *, target_id="1"):
    with Session(engine) as db:
        seed_catalogue(db)
        db.commit()
    with tenant_context(tenant):
        with Session(engine) as db:
            bind_request_session(db)
            from datetime import timedelta
            from src.app.domain_events.models import Rule
            stamp = now()
            db.add(Rule(event_type="person.created", target_kind="channel", target_id=target_id,
                        enabled=True, created_at=stamp - timedelta(seconds=1),
                        updated_at=stamp - timedelta(seconds=1)))
            db.flush()
            event = DomainEvent(event_type="person.created", entity_id=1, created_at=stamp, dispatched_at=stamp)
            db.add(event)
            db.flush()
            db.add(Delivery(event_id=event.id, target_kind="channel", target_id=target_id,
                            status="pending", next_attempt=stamp))
            db.commit()
            return event.id


def _clear_deliveries(engine):
    with tenant_context(_city()):
        with Session(engine) as db:
            bind_request_session(db)
            for row in db.scalars(select(Delivery)):
                db.delete(row)
            db.commit()


def test_skip_locked_claim_is_exclusive(pg_engine):
    _clear_deliveries(pg_engine)
    _seed_delivery(pg_engine, _city(), target_id="C-LOCK")
    first = Session(pg_engine)
    second = Session(pg_engine)
    try:
        with tenant_context(_city()):
            bind_request_session(first)
            bind_request_session(second)
            claimed = first.scalar(select(Delivery).where(Delivery.target_id == "C-LOCK")
                                   .with_for_update(skip_locked=True))
            assert claimed is not None
            skipped = second.scalar(select(Delivery).where(Delivery.target_id == "C-LOCK")
                                    .with_for_update(skip_locked=True))
            assert skipped is None
            first.rollback()
            recovered = second.scalar(select(Delivery).where(Delivery.target_id == "C-LOCK")
                                      .with_for_update(skip_locked=True))
            assert recovered is not None
            second.rollback()
    finally:
        first.close()
        second.close()


def test_expired_lease_is_recovered_and_stale_completion_is_fenced(pg_engine, monkeypatch):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({"enabled": True}, None))
    _clear_deliveries(pg_engine)
    _seed_delivery(pg_engine, _city(), target_id="C-LEASE")
    stamp = now()

    async def verify():
        engine = dispatch.make_engine(pg_engine.url)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        with tenant_context(_city()):
            async with sessions.begin() as session:
                await session.run_sync(bind_request_session)
                claimed = await dispatch.claim_delivery(session, at=stamp)
                assert claimed and claimed["send"] and claimed["token"]
                row = await session.get(Delivery, claimed["id"])
                assert row.claim_token == claimed["token"]
                assert row.lease_expires_at > stamp
            async with sessions.begin() as session:
                await session.run_sync(bind_request_session)
                held = await dispatch.claim_delivery(session, at=stamp + timedelta(seconds=1))
                assert held is None
            later = stamp + timedelta(seconds=outbox.LEASE_SECONDS + 1)
            async with sessions.begin() as session:
                await session.run_sync(bind_request_session)
                recovered = await dispatch.recover_expired_deliveries(session, at=later)
                assert recovered == 1
            async with sessions.begin() as session:
                await session.run_sync(bind_request_session)
                fresh = await dispatch.claim_delivery(session, at=later)
                assert fresh and fresh["token"] != claimed["token"]
            async with sessions.begin() as session:
                await session.run_sync(bind_request_session)
                assert not await dispatch.complete_delivery(
                    session, claimed, at=later, provider_message_id="stale")
                row = await session.get(Delivery, claimed["id"])
                assert row.status == "pending"
                assert row.claim_token == fresh["token"]
                assert await dispatch.complete_delivery(
                    session, fresh, at=later, provider_message_id="ts-1")
                row = await session.get(Delivery, claimed["id"])
                assert row.status == "sent"
                assert row.provider_message_id == "ts-1"
                assert row.claim_token is None
        await engine.dispose()

    asyncio.run(verify())


def test_runtime_cannot_claim_another_tenants_delivery(pg_engine):
    _seed_delivery(pg_engine, _city(), target_id="C-CITY")
    with tenant_context(_midrand()):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(Delivery.id).where(Delivery.target_id == "C-CITY")) is None
            db.commit()
    with tenant_context(_city()):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(Delivery.id).where(Delivery.target_id == "C-CITY")) is not None


def test_pooled_connection_reset_clears_tenant_before_reuse(pg_engine):
    _seed_delivery(pg_engine, _city(), target_id="C-RESET")
    raw = pg_engine.raw_connection()
    try:
        dbapi = raw.dbapi_connection if hasattr(raw, "dbapi_connection") else raw.connection
        cursor = dbapi.cursor()
        cursor.execute(f"SET ROLE {RUNTIME_ROLE}")
        cursor.execute("SELECT set_config(%s, %s, false)", (TENANT_SETTING, CITYCHURCH_ID))
        cursor.execute("SELECT COUNT(*) FROM domain_notification_deliveries WHERE target_id = 'C-RESET'")
        assert cursor.fetchone()[0] == 1
        cursor.close()
        dbapi.commit()
        reset_connection_scope(dbapi, batch_reset=True)
        cursor = dbapi.cursor()
        cursor.execute("SELECT current_setting(%s, true)", (TENANT_SETTING,))
        assert cursor.fetchone()[0] in ("", None)
        cursor.execute(f"SET ROLE {RUNTIME_ROLE}")
        cursor.execute("SELECT set_config(%s, '', true)", (TENANT_SETTING,))
        cursor.execute("SELECT COUNT(*) FROM domain_notification_deliveries")
        assert cursor.fetchone()[0] == 0
        cursor.close()
    finally:
        raw.close()
