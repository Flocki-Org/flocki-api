"""PostgreSQL isolation tests. SQLite is not a substitute for these checks."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from src.app.database import Base, build_database_url
from src.app.model_registry import import_all_models
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.migrate import apply_tenant_isolation, classify_catalogue
from src.app.users.models.database.models import User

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
    db_name = "flocki_tenant_isolation"
    try:
        with admin.connect() as connection:
            connection.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
            connection.execute(text(f"CREATE DATABASE {db_name}"))
    except Exception as exc:
        if os.getenv("CI") == "true":
            raise
        pytest.skip(f"PostgreSQL is required for isolation tests: {exc}")
    url = _admin_url().rsplit("/", 1)[0] + f"/{db_name}"
    engine = create_engine(url)
    with engine.begin() as connection:
        Base.metadata.create_all(bind=connection)
        apply_tenant_isolation(connection)
    yield engine
    engine.dispose()
    with admin.connect() as connection:
        connection.execute(text(f"DROP DATABASE IF EXISTS {db_name}"))
    admin.dispose()


def test_catalogue_classifies_every_table(pg_engine):
    result = classify_catalogue(pg_engine)
    assert result["unclassified"] == []
    assert "tenants" not in result["missing"]
    assert "people" not in result["missing"]


def test_missing_tenant_setting_hides_rows(pg_engine):
    city = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
    with tenant_context(city):
        with Session(pg_engine) as db:
            db.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
            db.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
            db.add(User(first_name="Ada", last_name="City", email="same@example.com", mobile_number=""))
            db.commit()
    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, '', true)"), {"s": TENANT_SETTING})
        count = connection.scalar(text("SELECT COUNT(*) FROM users"))
        assert count == 0


def test_runtime_cannot_read_or_write_another_tenant(pg_engine):
    city = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
    other = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "pending_setup")
    with tenant_context(city):
        with Session(pg_engine) as db:
            db.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
            db.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
            db.add(User(first_name="City", last_name="User", email="shared@example.com", mobile_number=""))
            db.commit()
    with tenant_context(other):
        with Session(pg_engine) as db:
            db.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
            db.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
            db.add(User(first_name="Other", last_name="User", email="shared@example.com", mobile_number=""))
            db.commit()
            emails = [row[0] for row in db.execute(text("SELECT email FROM users ORDER BY email"))]
            assert emails == ["shared@example.com"]
            other_count = db.scalar(text("SELECT COUNT(*) FROM users WHERE first_name = 'City'"))
            assert other_count == 0
    with pg_engine.connect() as connection:
        connection.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        with pytest.raises(Exception):
            connection.execute(
                text(
                    "INSERT INTO users (first_name, last_name, email, mobile_number, enabled, tenant_id) "
                    "VALUES ('X', 'Y', 'cross@example.com', '', true, :tenant)"
                ),
                {"tenant": CITYCHURCH_ID},
            )
            connection.commit()


def test_composite_fk_rejects_cross_tenant_person(pg_engine):
    with pg_engine.begin() as connection:
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": CITYCHURCH_ID})
        person_id = connection.scalar(text(
            "INSERT INTO people (first_name, last_name, tenant_id) VALUES ('Pat', 'City', :t) RETURNING id"
        ), {"t": CITYCHURCH_ID})
        connection.execute(text("SELECT set_config(:s, :v, true)"), {"s": TENANT_SETTING, "v": MIDRAND_ID})
        with pytest.raises(Exception):
            connection.execute(text(
                "INSERT INTO users (first_name, last_name, email, mobile_number, enabled, person_id, tenant_id) "
                "VALUES ('Pat', 'Other', 'pat@example.com', '', true, :pid, :t)"
            ), {"pid": person_id, "t": MIDRAND_ID})


def test_runtime_role_cannot_bypass_rls(pg_engine):
    with pg_engine.connect() as connection:
        row = connection.execute(text(
            "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = :role"
        ), {"role": RUNTIME_ROLE}).one()
        assert row.rolsuper is False
        assert row.rolbypassrls is False
        forced = connection.scalar(text(
            "SELECT relforcerowsecurity FROM pg_class WHERE relname = 'users'"
        ))
        assert forced is True


def test_bound_request_role_and_tenant_survive_commit_and_pool_reuse(pg_engine):
    from src.app.tenancy.classification import CONTROL_ROLE
    from src.app.tenancy.session import bind_control_session, bind_request_session

    with tenant_context(TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")):
        with Session(pg_engine) as db:
            bind_request_session(db)
            for _ in range(2):
                assert db.scalar(text("SELECT current_user")) == RUNTIME_ROLE
                assert db.scalar(text("SELECT current_setting(:s, true)"), {"s": TENANT_SETTING}) == CITYCHURCH_ID
                assert db.scalar(text("SELECT count(*) FROM users WHERE tenant_id != :t"), {"t": CITYCHURCH_ID}) == 0
                db.commit()
        with Session(pg_engine) as control:
            bind_control_session(control)
            assert control.scalar(text("SELECT current_user")) == CONTROL_ROLE
            assert control.scalar(text("SELECT count(*) FROM users")) == 0
            assert control.scalar(text("SELECT count(*) FROM tenants")) >= 2


def test_set_null_foreign_key_preserves_tenant(pg_engine):
    from src.app.tenancy.session import bind_request_session
    from src.app.users.models.database.models import AccountLink
    from datetime import datetime, timedelta

    with tenant_context(TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")):
        with Session(pg_engine) as db:
            bind_request_session(db)
            target = User(email="target-fk@example.org")
            issuer = User(email="issuer-fk@example.org")
            db.add_all([target, issuer])
            db.flush()
            link = AccountLink(user_id=target.id, issued_by_user_id=issuer.id, kind="invite",
                               token_hash="a"*64, expires_at=datetime.now() + timedelta(days=1))
            db.add(link)
            db.flush()
            link_id = link.id
            db.delete(issuer)
            db.commit()
            refreshed = db.get(AccountLink, link_id)
            assert refreshed.issued_by_user_id is None
            assert str(refreshed.tenant_id) == CITYCHURCH_ID


def test_shared_registry_rls_repair_preserves_restricted_role_access(pg_engine):
    from sqlalchemy.exc import DBAPIError
    from src.app.tenancy.classification import CONTROL_ROLE
    from src.app.tenancy.migrate import apply_shared_registry_rls

    # Simulate Supabase's auto-RLS: the shared tables exist and the restricted
    # roles already have the migration-056 grants, but no policies exist.
    with pg_engine.begin() as connection:
        # Older fixture tests intentionally exercise persistent SET ROLE on
        # their own engine. Production uses SET LOCAL ROLE and pool reset.
        connection.execute(text("RESET ROLE"))
        connection.execute(text("ALTER TABLE public.tenants ENABLE ROW LEVEL SECURITY"))
        connection.execute(text("ALTER TABLE public.domain_event_types ENABLE ROW LEVEL SECURITY"))
        connection.execute(text(
            "INSERT INTO domain_event_types (key, label, scope_kind) "
            "VALUES ('fixture.tenant_test', 'Fixture event', 'global')"
        ))
    with pg_engine.begin() as connection:
        connection.execute(text(f"SET LOCAL ROLE {CONTROL_ROLE}"))
        assert connection.scalar(text("SELECT count(*) FROM tenants")) == 0
    with pg_engine.begin() as connection:
        connection.execute(text(f"SET LOCAL ROLE {RUNTIME_ROLE}"))
        assert connection.scalar(text("SELECT count(*) FROM domain_event_types")) == 0

    with pg_engine.begin() as connection:
        # Repeat to cover the case where the live repair is already installed.
        apply_shared_registry_rls(connection)
        apply_shared_registry_rls(connection)
        policies = connection.execute(text(
            "SELECT tablename, policyname, roles::text[], cmd FROM pg_policies "
            "WHERE schemaname = 'public' AND tablename IN ('tenants', 'domain_event_types')"
        )).all()
        assert {(table, name, tuple(roles), command) for table, name, roles, command in policies} == {
            ("tenants", "flocki_tenants_runtime_select", (RUNTIME_ROLE,), "SELECT"),
            ("tenants", "flocki_tenants_control_access", (CONTROL_ROLE,), "ALL"),
            ("domain_event_types", "flocki_domain_event_types_runtime_select", (RUNTIME_ROLE,), "SELECT"),
        }

    with pg_engine.begin() as connection:
        connection.execute(text(f"SET LOCAL ROLE {RUNTIME_ROLE}"))
        assert connection.scalar(text("SELECT slug FROM tenants WHERE id = :id"), {"id": CITYCHURCH_ID}) == "citychurch"
        assert connection.scalar(text("SELECT label FROM domain_event_types WHERE key = 'fixture.tenant_test'")) == "Fixture event"
        with pytest.raises(DBAPIError):
            connection.execute(text("UPDATE tenants SET status = 'archived'"))
    with pg_engine.begin() as connection:
        connection.execute(text(f"SET LOCAL ROLE {RUNTIME_ROLE}"))
        with pytest.raises(DBAPIError):
            connection.execute(text("UPDATE domain_event_types SET label = 'Forbidden'"))
    tenant_id = uuid4()
    with pg_engine.begin() as connection:
        connection.execute(text(f"SET LOCAL ROLE {CONTROL_ROLE}"))
        connection.execute(text(
            "INSERT INTO tenants (id, slug, status, created_at, updated_at) "
            "VALUES (:id, 'fixture-registry-test', 'pending_setup', now(), now())"
        ), {"id": tenant_id})
        assert connection.scalar(text("SELECT slug FROM tenants WHERE id = :id"), {"id": tenant_id}) == "fixture-registry-test"
        connection.execute(text("UPDATE tenants SET status = 'active' WHERE id = :id"), {"id": tenant_id})
        assert connection.scalar(text("SELECT status FROM tenants WHERE id = :id"), {"id": tenant_id}) == "active"
        connection.execute(text("DELETE FROM tenants WHERE id = :id"), {"id": tenant_id})
    with pg_engine.begin() as connection:
        connection.execute(text(f"SET LOCAL ROLE {CONTROL_ROLE}"))
        with pytest.raises(DBAPIError):
            connection.execute(text("UPDATE domain_event_types SET label = 'Forbidden'"))

    # This built-in role has broad SELECT privileges but does not bypass RLS;
    # no public/default-grant role gains access through these policies.
    with pg_engine.begin() as connection:
        connection.execute(text("SET LOCAL ROLE pg_read_all_data"))
        assert connection.scalar(text("SELECT count(*) FROM tenants")) == 0
        assert connection.scalar(text("SELECT count(*) FROM domain_event_types")) == 0
