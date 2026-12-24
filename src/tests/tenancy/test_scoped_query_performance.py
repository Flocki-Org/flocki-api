"""Performance changes retain role, tenant, alias and relationship isolation."""
import asyncio
import re
from datetime import datetime, timedelta
from uuid import UUID

import pytest
from sqlalchemy import create_engine, event, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session, aliased, joinedload, selectinload

from src.app.database import Base
from src.app.domain_events.dispatch import make_engine
from src.app.domain_events.models import DomainEventType
from src.app.people.models.database.models import Person, SocialMediaLink
from src.app.slack import State
from src.app.tenancy.classification import CITYCHURCH_ID, CONTROL_ROLE, CONTROL_SETTING, MIDRAND_ID, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.migrate import apply_shared_registry_rls
from src.app.tenancy.models import ProvisioningCredential, Tenant
from src.app.tenancy.registry import lookup_registered_tenant
from src.app.tenancy.session import _apply_connection_scope, bind_control_session, bind_registry_session, bind_request_session, bind_tenant_connection, reset_connection_scope
from src.tests.tenancy.test_postgres_isolation import pg_engine  # noqa: F401


CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "pending_setup")


@pytest.fixture
def sqlite_rows():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with engine.begin() as conn:
        conn.execute(Person.__table__.insert(), [
            {"id": 1, "first_name": "City", "tenant_id": CITY.id},
            {"id": 2, "first_name": "Other", "tenant_id": OTHER.id},
        ])
        # Deliberately construct a mixed relation using raw SQL on SQLite
        # (production PostgreSQL additionally forbids this FK via RLS).
        conn.execute(SocialMediaLink.__table__.insert(), [
            {"id": 1, "person_id": 1, "type": "local", "tenant_id": CITY.id},
            {"id": 2, "person_id": 1, "type": "cross", "tenant_id": OTHER.id},
            {"id": 3, "person_id": 2, "type": "other", "tenant_id": OTHER.id},
        ])
        conn.execute(State.__table__.insert(), [
            {"tenant_id": CITY.id, "key": "config", "data": {"v": 1}},
            {"tenant_id": OTHER.id, "key": "config", "data": {"v": 2}},
        ])
        conn.execute(Tenant.__table__.insert(), [
            {"id": CITY.id, "slug": CITY.slug, "status": CITY.status},
            {"id": OTHER.id, "slug": OTHER.slug, "status": OTHER.status},
        ])
        conn.execute(DomainEventType.__table__.insert(), [
            {"key": "fixture.event", "label": "Fixture", "scope_kind": "global"},
        ])
        conn.execute(ProvisioningCredential.__table__.insert(), [
            {"tenant_id": CITY.id, "token_hash": "a"*64, "admin_email": "city@example.org",
             "expires_at": datetime.now() + timedelta(hours=1), "created_by": "fixture"},
            {"tenant_id": OTHER.id, "token_hash": "b"*64, "admin_email": "other@example.org",
             "expires_at": datetime.now() + timedelta(hours=1), "created_by": "fixture"},
        ])
    yield engine
    engine.dispose()


@pytest.mark.parametrize("loader", ["lazy", "selectin", "joined"])
def test_one_criterion_filters_every_relationship_and_alias(sqlite_rows, loader):
    engine = sqlite_rows
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def capture(conn, cursor, statement, params, ctx, many):
        statements.append(statement)

    with tenant_context(CITY), Session(engine) as db:
        query = select(Person)
        if loader == "selectin":
            query = query.options(selectinload(Person.social_media_links))
        elif loader == "joined":
            query = query.options(joinedload(Person.social_media_links))
        person, = db.execute(query).unique().scalars().all()
        assert person.id == 1
        assert [link.type for link in person.social_media_links] == ["local"]
        person_alias = aliased(Person)
        assert db.scalars(select(person_alias.id)).all() == [1]
        assert db.scalar(select(State)).data == {"v": 1}
        # Shared registry/catalogue and operator-only provisioning table remain
        # explicitly exempt from this generic ORM filter, as before.
        assert len(db.scalars(select(Tenant)).all()) == 2
        assert db.scalar(select(DomainEventType)).key == "fixture.event"
        assert len(db.scalars(select(ProvisioningCredential)).all()) == 2

    relation_sql = [sql for sql in statements if "social_media_links" in sql and sql.lstrip().startswith("SELECT")]
    assert relation_sql
    for sql in relation_sql:
        assert len(re.findall(r"social_media_links(?:_\d+)?\.tenant_id\s*=\s*\?", sql)) == 1

    # Compiled statement cache and alias reuse must bind the *new* tenant.
    with tenant_context(OTHER), Session(engine) as db:
        assert db.scalars(select(Person.id)).all() == [2]
        assert db.scalars(select(aliased(Person).id)).all() == [2]
        assert db.scalar(select(State)).data == {"v": 2}
        person, = db.scalars(select(Person).options(selectinload(Person.social_media_links))).all()
        assert [link.type for link in person.social_media_links] == ["other"]


def test_independent_lazy_load_without_parent_option_still_scopes(sqlite_rows):
    with tenant_context(CITY), Session(sqlite_rows) as db:
        person = Person(id=3, first_name="New")
        db.add(person)
        db.flush()
        db.execute(SocialMediaLink.__table__.insert(), [
            {"id": 4, "person_id": 3, "type": "local", "tenant_id": CITY.id},
            {"id": 5, "person_id": 3, "type": "cross", "tenant_id": OTHER.id},
        ])
        db.expire(person, ["social_media_links"])
        assert [link.type for link in person.social_media_links] == ["local"]


@pytest.fixture(scope="module")
def scoped_pg(pg_engine):
    with pg_engine.begin() as conn:
        apply_shared_registry_rls(conn)
    return pg_engine


def test_registry_live_status_and_least_privilege(scoped_pg):
    engine = scoped_pg
    assert lookup_registered_tenant(engine, "citychurch").status == "active"
    assert lookup_registered_tenant(engine, "midrandchapel").status == "pending_setup"
    assert lookup_registered_tenant(engine, "not-registered") is None
    try:
        with engine.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'suspended' WHERE slug = 'midrandchapel'"))
        assert lookup_registered_tenant(engine, "midrandchapel").status == "suspended"
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'pending_setup' WHERE slug = 'midrandchapel'"))

    with Session(engine) as db:
        bind_registry_session(db)
        assert db.scalar(text("SELECT current_user")) == RUNTIME_ROLE
        assert db.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == ""
        assert db.scalar(text("SELECT current_setting(:s, true)"), {"s": CONTROL_SETTING}) == ""
        assert db.scalar(text("SELECT count(*) FROM tenants")) >= 2
        with pytest.raises(DBAPIError):
            db.execute(text("UPDATE tenants SET status = 'archived'"))


def test_request_scope_missing_role_is_fail_closed(scoped_pg):
    with tenant_context(CITY), scoped_pg.connect() as conn:
        with pytest.raises(DBAPIError):
            _apply_connection_scope(conn, ("flocki_missing_role_fixture", CITY.id))
        with pytest.raises(DBAPIError):
            conn.execute(text("SELECT count(*) FROM people"))
        conn.rollback()


def test_batched_pool_cleanup_removes_persistent_legacy_scope(scoped_pg):
    engine = scoped_pg

    def reset(dbapi_connection, record):
        reset_connection_scope(dbapi_connection)

    event.listen(engine, "checkin", reset)
    try:
        with engine.connect() as conn:
            conn.execute(text("SET ROLE flocki_runtime"))
            conn.execute(text("SELECT set_config(:s, :v, false)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
            conn.execute(text("SELECT set_config(:s, 'on', false)"), {"s": CONTROL_SETTING})
            conn.commit()
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT current_user = session_user"))
            assert conn.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == ""
            assert conn.scalar(text("SELECT current_setting(:s, true)"), {"s": CONTROL_SETTING}) == ""
        with tenant_context(OTHER), Session(engine) as db:
            bind_request_session(db)
            assert db.scalar(text("SELECT current_user")) == RUNTIME_ROLE
            assert db.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == MIDRAND_ID
            db.commit()
            assert db.scalar(text("SELECT current_user")) == RUNTIME_ROLE
            assert db.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == MIDRAND_ID
        with Session(engine) as db:
            bind_control_session(db)
            assert db.scalar(text("SELECT current_user")) == CONTROL_ROLE
            assert db.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == ""
    finally:
        event.remove(engine, "checkin", reset)


def test_sync_and_async_background_transactions_rebind_after_commit(scoped_pg):
    with tenant_context(CITY), scoped_pg.begin() as conn:
        bind_tenant_connection(conn)
        assert conn.scalar(text("SELECT current_user")) == RUNTIME_ROLE
        assert conn.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == CITYCHURCH_ID

    async def verify():
        engine = make_engine(scoped_pg.url)
        try:
            sessions = async_sessionmaker(engine, expire_on_commit=False)
            with tenant_context(CITY):
                async with sessions() as db:
                    await db.run_sync(bind_request_session)
                    for _ in range(2):
                        assert await db.scalar(text("SELECT current_user")) == RUNTIME_ROLE
                        assert await db.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == CITYCHURCH_ID
                        await db.commit()
        finally:
            await engine.dispose()

    asyncio.run(verify())


def test_gateway_reflects_pending_suspended_status_immediately(initialized_app_database):
    from fastapi.testclient import TestClient
    from main import app
    from src.app.database import engine

    client = TestClient(app)
    headers = {"X-Flocki-Tenant": "midrandchapel"}
    assert client.get("/tenant/bootstrap", headers=headers).json()["status"] == "pending_setup"
    assert client.get("/church", headers=headers).status_code == 404
    try:
        with engine.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'suspended' WHERE slug = 'midrandchapel'"))
        assert client.get("/tenant/bootstrap", headers=headers).status_code == 404
    finally:
        with engine.begin() as conn:
            conn.execute(text("UPDATE tenants SET status = 'pending_setup' WHERE slug = 'midrandchapel'"))
    assert client.get("/tenant/bootstrap", headers=headers).status_code == 200
