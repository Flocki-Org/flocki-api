"""Use real PostgreSQL and the migrated runtime role, not SQLite."""
from uuid import UUID, uuid4

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from src.app.customfields.models.database.models import CustomFieldTab, CustomFieldDefinition, CustomFieldValue
from src.app.database import SessionLocal
from src.app.people.models.database.models import Person
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.session import bind_request_session


def ctx(tenant, slug):
    return TenantContext(UUID(tenant), slug, "active")


def test_custom_field_tab_and_person_references_are_tenant_scoped(initialized_app_database):
    suffix = uuid4().hex[:8]
    with tenant_context(ctx(CITYCHURCH_ID, "citychurch")), SessionLocal() as db:
        bind_request_session(db)
        tab = CustomFieldTab(name=f"Training {suffix}")
        person = Person(first_name="Test", last_name=suffix)
        db.add_all([tab, person]); db.flush()
        field = CustomFieldDefinition(name=f"Check {suffix}", field_type="boolean", entity_type="person", tab_id=tab.id)
        db.add(field); db.flush()
        db.add(CustomFieldValue(field_id=field.id, entity_type="person", entity_id=person.id, value_bool=False))
        tab_id, person_id, field_id = tab.id, person.id, field.id
        db.commit()
    with tenant_context(ctx(MIDRAND_ID, "midrandchapel")), SessionLocal() as db:
        bind_request_session(db)
        assert db.get(CustomFieldTab, tab_id) is None
        assert db.get(CustomFieldDefinition, field_id) is None
        assert not db.scalars(select(CustomFieldValue).where(CustomFieldValue.field_id == field_id)).all()
        db.add(CustomFieldDefinition(name=f"Wrong tab {suffix}", field_type="text", entity_type="person", tab_id=tab_id))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
        local = CustomFieldDefinition(name=f"Local {suffix}", field_type="text", entity_type="person")
        db.add(local); db.flush()
        db.add(CustomFieldValue(field_id=local.id, entity_type="person", entity_id=person_id, value_text="Cross tenant"))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()
    with tenant_context(ctx(CITYCHURCH_ID, "citychurch")), SessionLocal() as db:
        bind_request_session(db)
        assert db.scalar(select(CustomFieldValue.value_bool).where(CustomFieldValue.field_id == field_id)) is False
