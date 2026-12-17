
from fastapi import HTTPException
import pytest
from sqlalchemy import select

from fastapi import Depends
from src.app.access.policy import enforce_access, rule
from src.app.audit.models.database.models import AuditLog
from src.app.events.models.database.models import NamedServiceTemplate
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.imports.models.database.models import ExternalReference
from src.app.people.models.database.models import Person, PersonEmail, PersonPhone, PersonRelationship, PersonStatusHistory
from src.app.people.routers import person
from src.app.people.services.personMerge import MERGE_HISTORY_FIELD, PersonMerge
from src.tests.users.test_account_lifecycle import portal, sign_in
from src.tests.people.test_people_groups_expansion import services  # noqa: F401


def profiles(db):
    first = Person(first_name="Angie", last_name="Jones", email="primary@example.com", lifecycle_status="member")
    second = Person(first_name="Angela", last_name="Jones", middle_name="Grace", lifecycle_status="visitor", exclude_from_member_maps=True)
    third = Person(first_name="Nandi", last_name="Jones", lifecycle_status="member")
    db.add_all((first, second, third))
    db.flush()
    return first.id, second.id, third.id


def test_reviewed_merge_preserves_profile_relationships_contacts_and_membership(services):
    db = services["db"]
    primary, duplicate, relative = profiles(db)
    group = Group(name="Bible study")
    db.add(group)
    db.flush()
    db.add_all([
        GroupMembership(group_id=group.id, person_id=duplicate, status="active"),
        PersonRelationship(person_id=relative, related_person_id=duplicate, relationship_type="sibling"),
        PersonEmail(person_id=primary, email="primary@example.com", is_primary=True),
        PersonEmail(person_id=duplicate, email="secondary@example.com", is_primary=True),
        PersonPhone(person_id=duplicate, phone_type="mobile", number="+27000000000", is_primary=True),
    ])
    db.commit()
    merge = PersonMerge(db)
    preview = merge.preview(primary, duplicate)
    assert preview["blockers"] == []
    assert preview["conflicts"]["first_name"] == {"keep": "Angie", "archive": "Angela"}
    assert preview["copy_fields"] == ["middle_name"]
    assert db.get(Person, duplicate).archived_at is None
    assert merge.apply(primary, duplicate, preview["token"], None)["person_id"] == primary

    db.expire_all()
    assert db.get(Person, primary).first_name == "Angie"
    assert db.get(Person, primary).middle_name == "Grace"
    assert db.get(Person, primary).lifecycle_status == "member"
    assert db.get(Person, primary).exclude_from_member_maps is True
    assert db.get(Person, duplicate).lifecycle_status == "archived"
    assert db.get(Person, duplicate).first_name == "Angela"
    assert [(row.email, row.is_primary) for row in db.scalars(select(PersonEmail).order_by(PersonEmail.id))] == [
        ("primary@example.com", True), ("secondary@example.com", False),
    ]
    assert db.scalar(select(PersonPhone)).person_id == primary
    assert db.scalar(select(PersonRelationship)).related_person_id == primary
    assert db.scalar(select(GroupMembership)).person_id == primary
    assert db.scalar(select(PersonStatusHistory).where(PersonStatusHistory.field_name == MERGE_HISTORY_FIELD)).new_value == str(primary)
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "merge"))
    assert entry.summary["archived_person_id"] == duplicate
    assert "Angela" not in str(entry.summary)
    with pytest.raises(HTTPException, match="cannot be restored"):
        person.restore_person(duplicate, services["people"], current_user=None)


def test_changed_profile_requires_fresh_review(services):
    db = services["db"]
    primary, duplicate, _ = profiles(db)
    db.commit()
    merge = PersonMerge(db)
    preview = merge.preview(primary, duplicate)
    db.get(Person, duplicate).last_name = "Different"
    db.commit()
    with pytest.raises(HTTPException) as error:
        merge.apply(primary, duplicate, preview["token"], None)
    assert error.value.status_code == 409
    assert db.get(Person, duplicate).archived_at is None
    assert db.get(Person, primary).middle_name is None


def test_merge_blocks_import_source_and_conflicting_memberships(services):
    db = services["db"]
    primary, duplicate, _ = profiles(db)
    group = Group(name="Study")
    db.add(group)
    db.flush()
    db.add_all([
        ExternalReference(source="elvanto", entity_type="person", entity_id=duplicate, external_id="other-id"),
        GroupMembership(group_id=group.id, person_id=primary, status="active"),
        GroupMembership(group_id=group.id, person_id=duplicate, status="inactive"),
    ])
    db.commit()
    preview = PersonMerge(db).preview(primary, duplicate)
    assert any("import source" in msg for msg in preview["blockers"])
    assert any("group membership differs" in msg for msg in preview["blockers"])
    assert db.get(Person, duplicate).archived_at is None


def test_merge_rejects_self_and_guards_both_routes(services):
    db = services["db"]
    primary, duplicate, _ = profiles(db)
    with pytest.raises(HTTPException) as error:
        PersonMerge(db).preview(primary, primary)
    assert error.value.status_code == 422
    for path in ("/people/merge/preview", "/people/merge"):
        assert rule("POST", path, person.__name__) == "superadmin"


def test_template_assignment_requires_review_before_archiving(services):
    db = services["db"]
    primary, duplicate, _ = profiles(db)
    db.add(NamedServiceTemplate(name="Sunday", name_key="sunday", items=[{"person_id": duplicate}]))
    db.commit()
    preview = PersonMerge(db).preview(primary, duplicate)
    assert any("service template" in message for message in preview["blockers"])


def test_http_merge_denies_other_roles_and_commits_for_superadmin(portal):
    client, _engine, (_admin, lydia, _maya, noah), _aid = portal
    client.app.include_router(person.router, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(client, "admin@example.com")
    office, _ = sign_in(client, "maya@example.com")
    pair = {"primary_id": lydia, "duplicate_id": noah}
    assert client.post("/people/merge/preview", json=pair).status_code == 401
    assert client.post("/people/merge/preview", json=pair, headers=office).status_code == 403
    preview = client.post("/people/merge/preview", json=pair, headers=admin)
    assert preview.status_code == 200, preview.text
    assert preview.headers["cache-control"] == "private, no-store"
    token = preview.json()["token"]
    assert client.post("/people/merge", json={**pair, "token": token}, headers=office).status_code == 403
    result = client.post("/people/merge", json={**pair, "token": token}, headers=admin)
    assert result.status_code == 200, result.text
    assert result.json() == {"person_id": lydia, "archived_person_id": noah}
    assert client.post(f"/people/{noah}/restore", headers=admin).status_code == 409
