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
