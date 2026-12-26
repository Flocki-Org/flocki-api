"""PostgreSQL isolation for Trello OAuth state and connections."""
from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.migrate import apply_tenant_isolation
from src.app.tenancy.session import bind_request_session
from src.app.trello.models import (
    TrelloBoardMapping,
    TrelloBoardRegistry,
    TrelloColumnMapping,
    TrelloConnection,
    TrelloOAuthState,
    TrelloSyncAudit,
    TrelloSyncInbox,
    TrelloSyncOutbox,
    TrelloWebhookRegistration,
)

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
    db_name = "flocki_trello_isolation"
    try:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
            connection.execute(text(f"CREATE DATABASE {db_name}"))
    except Exception as exc:
        if os.getenv("CI") == "true":
            raise
        pytest.skip(f"PostgreSQL is required for Trello isolation tests: {exc}")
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


def test_trello_rows_are_invisible_across_tenants(pg_engine):
    city, other = _city(), _other()
    from datetime import UTC, datetime
    now = datetime.now(UTC).replace(tzinfo=None)
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            db.add(TrelloConnection(id=uuid4(), status="connected", trello_member_id="m1",
                                    access_token_encrypted="cipher", key_version=1))
            db.add(TrelloOAuthState(state_hash="city-hash", initiated_by=1,
                                    code_verifier_encrypted="verifier", redirect_uri="https://example.test/callback",
                                    expires_at=now))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(TrelloConnection)) is None
            assert db.scalar(select(TrelloOAuthState)) is None
            db.add(TrelloConnection(id=uuid4(), status="connected", trello_member_id="m2",
                                    access_token_encrypted="other", key_version=1))
            db.commit()
    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
        assert connection.scalar(text("SELECT COUNT(*) FROM trello_connections")) == 1
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        assert connection.scalar(text("SELECT trello_member_id FROM trello_connections")) == "m2"


def test_schema_revision_includes_trello_auth():
    from src.app.schema_updates import REVISIONS
    assert "070_trello_auth" in REVISIONS
    assert "071_trello_mappings" in REVISIONS
    assert "072_trello_sync" in REVISIONS
    assert "073_trello_phase4" in REVISIONS
    assert "074_trello_phase5" in REVISIONS
    assert "075_trello_phase6" in REVISIONS
    assert "076_trello_phase7" in REVISIONS


def test_trello_mappings_are_invisible_across_tenants(pg_engine):
    city, other = _city(), _other()
    mapping_id = uuid4()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            db.add(TrelloBoardMapping(id=mapping_id, connection_id=uuid4(), ministry_id=1,
                                      trello_board_id="board-city", direction="bidirectional",
                                      mapping_revision=1, status="draft"))
            db.flush()
            db.add(TrelloColumnMapping(board_mapping_id=mapping_id, local_column_id=1,
                                       trello_list_id="list-1", inbound_enabled=True, active=True))
            db.add(TrelloBoardRegistry(trello_board_id="board-city", tenant_id=city.id, mapping_id=mapping_id))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(TrelloBoardMapping)) is None
            assert db.scalar(select(TrelloColumnMapping)) is None
            claimed = db.get(TrelloBoardRegistry, "board-city")
            assert claimed is not None
            assert claimed.tenant_id == city.id


def test_trello_sync_rows_are_invisible_across_tenants(pg_engine):
    city, other = _city(), _other()
    mapping_id = uuid4()
    registration_id = uuid4()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            db.add(TrelloSyncOutbox(board_mapping_id=mapping_id, task_id=1, event_type="TASK_CREATED",
                                    local_version=1, mapping_revision=1, payload={}, status="pending"))
            db.add(TrelloSyncInbox(registration_id=registration_id, action_id="act-city", payload={}, status="pending"))
            db.add(TrelloWebhookRegistration(id=registration_id, tenant_id=city.id, connection_id=uuid4(),
                                             board_mapping_id=mapping_id, trello_board_id="board-city",
                                             callback_url="https://citychurch.flocki.cloud/api/webhooks/trello/x",
                                             status="active"))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(TrelloSyncOutbox)) is None
            assert db.scalar(select(TrelloSyncInbox)) is None
            claimed = db.get(TrelloWebhookRegistration, registration_id)
            assert claimed is not None
            assert claimed.tenant_id == city.id


def test_trello_audit_rows_are_invisible_across_tenants(pg_engine):
    city, other = _city(), _other()
    mapping_id = uuid4()
    with tenant_context(city):
        with Session(pg_engine) as db:
            bind_request_session(db)
            db.add(TrelloSyncAudit(board_mapping_id=mapping_id, kind="pause", status="done", detail="paused"))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            bind_request_session(db)
            assert db.scalar(select(TrelloSyncAudit)) is None
