from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.app.access.catalog import CATALOGUE, STARTER_ROLES
from src.app.access.models import PersonRole, Role
from src.app.access.service import (
    Grant, RoleInput, bootstrap_superadmin, delete_role, load_grants, protect_last_superadmin,
    save_role, scopes_for, set_person_roles,
)
from src.app.audit.models.database.models import AuditLog
from src.app.database import Base
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User


@pytest.fixture
def ctx():
    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        user = User(email="admin@flocki.org", first_name="Fixed", last_name="Admin", password="test")
        person = Person(first_name="Guest")
        db.add_all([user, person])
        db.commit()
        bootstrap_superadmin(db)
        yield db, user, person


def actor(user):
    return SimpleNamespace(user_id=user.id, person_id=user.person_id)


def role(db, key):
    return db.scalar(select(Role).where(Role.key == key))


def test_catalogue_starter_grants_and_service_leader_global(ctx):
    db, admin, person = ctx
    assert admin.person_id is not None and admin.person_id != person.id
    assert scopes_for(db, admin.person_id, "roles.assign") == {"global"}
    for _, _, presets in STARTER_ROLES.values():
        assert all(scope in CATALOGUE[key]["scopes"] for key, scope in presets)
    set_person_roles(db, actor(admin), person.id, [role(db, "service-leader").id])
    assert scopes_for(db, person.id, "services.edit") == {"global"}
    assert scopes_for(db, person.id, "sermons.private_view") == set()
    assert scopes_for(db, person.id, "services.assign_leader") == set()


def test_custom_role_updates_apply_live_and_are_audited(ctx):
    db, admin, person = ctx
    coordinator = save_role(db, actor(admin), RoleInput(
        name=" Sunday helper ", grants=[Grant(permission="services.view", scope="team"), Grant(permission="songs.view")]))
    access = set_person_roles(db, actor(admin), person.id, [coordinator.id])
    assert {g.permission for g in access.effective_permissions} == {"services.view", "songs.view"}
    save_role(db, actor(admin), RoleInput(name="Sunday helper", grants=[Grant(permission="services.view", scope="assigned")]),
              coordinator.id)
    assert scopes_for(db, person.id, "services.view") == {"assigned"}
    assert scopes_for(db, person.id, "songs.view") == set()
    with pytest.raises(HTTPException) as conflict:
        delete_role(db, actor(admin), coordinator.id)
    assert conflict.value.status_code == 409
    set_person_roles(db, actor(admin), person.id, [])
    delete_role(db, actor(admin), coordinator.id)
    assert not load_grants(db, person.id)
    assert {x.action for x in db.scalars(select(AuditLog))} >= {"create", "assign_roles", "update", "delete"}


def test_unknown_scope_rejected_and_delegation_does_not_escalate(ctx):
    db, admin, person = ctx
    with pytest.raises(ValidationError):
        RoleInput(name="Unknown", grants=[Grant(permission="songs.view", scope="own")])
    helper = save_role(db, actor(admin), RoleInput(name="Scoped delegate", grants=[
        Grant(permission="roles.create"), Grant(permission="roles.assign"), Grant(permission="roles.edit"),
        Grant(permission="services.view", scope="team"),
    ]))
    set_person_roles(db, actor(admin), person.id, [helper.id])
    delegate = SimpleNamespace(user_id=None, person_id=person.id)
    with pytest.raises(HTTPException) as denied:
        save_role(db, delegate, RoleInput(name="Escalated", grants=[Grant(permission="services.view")]))
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as denied:
        set_person_roles(db, delegate, person.id, [helper.id, role(db, "superadmin").id])
    assert denied.value.status_code == 403


def test_last_admin_guard_and_bootstrap_does_not_derive_from_email_afterward(ctx):
    db, admin, person = ctx
    admin_role = role(db, "superadmin")
    for invalid_change in (lambda: protect_last_superadmin(db, admin),
                           lambda: set_person_roles(db, actor(admin), admin.person_id, []),
                           lambda: delete_role(db, actor(admin), admin_role.id)):
        with pytest.raises(HTTPException) as denied:
            invalid_change()
        assert denied.value.status_code == 409
    admin.email = "renamed@example.org"
    other = User(email="admin@flocki.org", person_id=person.id, password="test")
    db.add(other)
    db.commit()
    bootstrap_superadmin(db)
    assert db.get(PersonRole, (person.id, admin_role.id)) is None
    assert scopes_for(db, admin.person_id, "roles.assign") == {"global"}
