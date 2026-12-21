from datetime import UTC, datetime

from fastapi import HTTPException
import pytest
from sqlalchemy import select

from fastapi import Depends
from src.app.access.policy import enforce_access, rule
from src.app.audit.models.database.models import AuditLog
from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldValue
from src.app.events.models.database.models import NamedServiceTemplate
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.imports.models.database.models import ExternalReference
from src.app.media.models.database.models import MediaItem
from src.app.people.models.database.models import (
    Address, PeopleAddress, Person, PersonEmail, PersonImage, PersonPhone, PersonRelationship, PersonStatusHistory,
)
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


def field_map(preview):
    return {item["name"]: item for item in preview["fields"]}


def required_choices(preview, side="survivor"):
    choices = {
        "fields": {name: side for name in preview["choices_required"]["fields"]},
        "custom_fields": {str(field_id): side for field_id in preview["choices_required"]["custom_fields"]},
        "social_links": {},
    }
    if preview["choices_required"]["photos"]:
        choices["photo_ids"] = [row["id"] for row in preview["photos"] if row["person_id"] == preview["survivor_id"]]
    if preview["choices_required"]["primary_email"]:
        emails = [row for row in preview["emails"] if row["person_id"] == preview["survivor_id"]] or preview["emails"]
        choices["primary_email_id"] = next((row["id"] for row in emails if row["is_primary"]), emails[0]["id"])
    if preview["choices_required"]["primary_phone"]:
        phones = [row for row in preview["phones"] if row["person_id"] == preview["survivor_id"]] or preview["phones"]
        choices["primary_phone_id"] = next((row["id"] for row in phones if row["is_primary"]), phones[0]["id"])
    if preview["choices_required"]["primary_address"]:
        addresses = [row for row in preview["addresses"] if row["person_id"] == preview["survivor_id"]] or preview["addresses"]
        choices["primary_address_id"] = next((row["id"] for row in addresses if row["is_primary"]), addresses[0]["id"])
    for link_type in preview["choices_required"]["social_links"]:
        match = next(row for row in preview["social_links"] if row["type"] == link_type and row["person_id"] == preview["survivor_id"])
        choices["social_links"][link_type] = match["id"]
    return choices


def test_reviewed_merge_preserves_profile_relationships_contacts_and_membership(services):
    db = services["db"]
    survivor, archived, relative = profiles(db)
    group = Group(name="Bible study")
    db.add(group)
    db.flush()
    db.add_all([
        GroupMembership(group_id=group.id, person_id=archived, status="active"),
        PersonRelationship(person_id=relative, related_person_id=archived, relationship_type="sibling"),
        PersonEmail(person_id=survivor, email="primary@example.com", is_primary=True),
        PersonEmail(person_id=archived, email="secondary@example.com", is_primary=True),
        PersonPhone(person_id=archived, phone_type="mobile", number="+27000000000", is_primary=True),
    ])
    db.commit()
    merge = PersonMerge(db)
    preview = merge.preview(survivor, archived)
    fields = field_map(preview)
    assert preview["blockers"] == []
    assert fields["first_name"]["conflict"] is True
    assert fields["first_name"]["survivor"] == "Angie"
    assert fields["first_name"]["archived"] == "Angela"
    assert fields["middle_name"]["conflict"] is False
    assert fields["middle_name"]["value"] == "Grace"
    assert preview["choices_required"]["primary_email"] is True
    assert {row["email"] for row in preview["emails"]} == {"primary@example.com", "secondary@example.com"}
    assert db.get(Person, archived).archived_at is None
    choices = required_choices(preview)
    choices["fields"]["exclude_from_member_maps"] = "archived"
    assert merge.apply(survivor, archived, preview["token"], choices, None)["person_id"] == survivor

    db.expire_all()
    assert db.get(Person, survivor).first_name == "Angie"
    assert db.get(Person, survivor).middle_name == "Grace"
    assert db.get(Person, survivor).lifecycle_status == "member"
    assert db.get(Person, survivor).exclude_from_member_maps is True
    assert db.get(Person, archived).lifecycle_status == "archived"
    assert db.get(Person, archived).first_name == "Angela"
    emails = list(db.scalars(select(PersonEmail).order_by(PersonEmail.id)))
    assert {(row.email, row.person_id) for row in emails} == {
        ("primary@example.com", survivor), ("secondary@example.com", survivor),
    }
    assert sum(1 for row in emails if row.is_primary) == 1
    assert db.scalar(select(PersonPhone)).person_id == survivor
    assert db.scalar(select(PersonRelationship)).related_person_id == survivor
    assert db.scalar(select(GroupMembership)).person_id == survivor
    assert db.scalar(select(PersonStatusHistory).where(PersonStatusHistory.field_name == MERGE_HISTORY_FIELD)).new_value == str(survivor)
    entry = db.scalar(select(AuditLog).where(AuditLog.action == "merge"))
    assert entry.summary["archived_person_id"] == archived
    assert "Angela" not in str(entry.summary)
    with pytest.raises(HTTPException, match="cannot be restored"):
        person.restore_person(archived, services["people"], current_user=None)


def test_conflict_requires_choice_and_can_take_archived_value(services):
    db = services["db"]
    survivor, archived, _ = profiles(db)
    db.get(Person, archived).pastoral_notes = "Call after Sunday"
    db.commit()
    merge = PersonMerge(db)
    preview = merge.preview(survivor, archived)
    assert field_map(preview)["pastoral_notes"]["archived"] == "Call after Sunday"
    assert "first_name" in preview["choices_required"]["fields"]
    with pytest.raises(HTTPException) as missing:
        merge.apply(survivor, archived, preview["token"], {"fields": {}}, None)
    assert missing.value.status_code == 422
    choices = required_choices(preview, side="archived")
    merge.apply(survivor, archived, preview["token"], choices, None)
    db.expire_all()
    assert db.get(Person, survivor).first_name == "Angela"
    assert db.get(Person, survivor).pastoral_notes == "Call after Sunday"


def test_changed_profile_requires_fresh_review(services):
    db = services["db"]
    survivor, archived, _ = profiles(db)
    db.commit()
    merge = PersonMerge(db)
    preview = merge.preview(survivor, archived)
    db.get(Person, archived).last_name = "Different"
    db.commit()
    with pytest.raises(HTTPException) as error:
        merge.apply(survivor, archived, preview["token"], required_choices(preview), None)
    assert error.value.status_code == 409
    assert db.get(Person, archived).archived_at is None
    assert db.get(Person, survivor).middle_name is None


def test_merge_blocks_import_source_and_conflicting_memberships(services):
    db = services["db"]
    survivor, archived, _ = profiles(db)
    group = Group(name="Study")
    db.add(group)
    db.flush()
    db.add_all([
        ExternalReference(source="elvanto", entity_type="person", entity_id=archived, external_id="other-id"),
        GroupMembership(group_id=group.id, person_id=survivor, status="active"),
        GroupMembership(group_id=group.id, person_id=archived, status="inactive"),
    ])
    db.commit()
    preview = PersonMerge(db).preview(survivor, archived)
    assert any("import source" in msg for msg in preview["blockers"])
    assert any("group membership differs" in msg for msg in preview["blockers"])
    assert db.get(Person, archived).archived_at is None


def test_merge_rejects_self_and_guards_both_routes(services):
    db = services["db"]
    survivor, archived, _ = profiles(db)
    with pytest.raises(HTTPException) as error:
        PersonMerge(db).preview(survivor, survivor)
    assert error.value.status_code == 422
    for path in ("/people/merge/preview", "/people/merge"):
        assert rule("POST", path, person.__name__) == "superadmin"


def test_template_assignment_requires_review_before_archiving(services):
    db = services["db"]
    survivor, archived, _ = profiles(db)
    db.add(NamedServiceTemplate(name="Sunday", name_key="sunday", items=[{"person_id": archived}]))
    db.commit()
    preview = PersonMerge(db).preview(survivor, archived)
    assert any("service template" in message for message in preview["blockers"])


def test_custom_fields_photos_and_primary_contacts_follow_choices(services):
    db = services["db"]
    survivor, archived, _ = profiles(db)
    field = CustomFieldDefinition(name="Shirt size", field_type="text", entity_type="person")
    db.add(field)
    db.flush()
    home = Address(street="Main", city="Durban")
    work = Address(street="Loop", city="Durban")
    first_image = MediaItem(created=datetime.now(UTC).replace(tzinfo=None), store="local", address="a.jpg", filename="a.jpg")
    second_image = MediaItem(created=datetime.now(UTC).replace(tzinfo=None), store="local", address="b.jpg", filename="b.jpg")
    db.add_all([home, work, first_image, second_image])
    db.flush()
    db.add_all([
        CustomFieldValue(field_id=field.id, entity_type="person", entity_id=survivor, value_text="M"),
        CustomFieldValue(field_id=field.id, entity_type="person", entity_id=archived, value_text="L"),
        PersonEmail(person_id=survivor, email="keep@example.com", is_primary=True),
        PersonEmail(person_id=archived, email="other@example.com", is_primary=True),
        PersonPhone(person_id=survivor, phone_type="mobile", number="111", is_primary=True),
        PersonPhone(person_id=archived, phone_type="mobile", number="222", is_primary=True),
        PeopleAddress(person_id=survivor, address_id=home.id, is_primary=True),
        PeopleAddress(person_id=archived, address_id=work.id, is_primary=True),
        PersonImage(created=datetime.now(UTC).replace(tzinfo=None), person_id=survivor, image_id=first_image.id),
        PersonImage(created=datetime.now(UTC).replace(tzinfo=None), person_id=archived, image_id=second_image.id),
    ])
    db.commit()
    merge = PersonMerge(db)
    preview = merge.preview(survivor, archived)
    custom = preview["custom_fields"][0]
    assert custom["conflict"] is True
    assert custom["survivor"]["value"] == "M"
    assert custom["archived"]["value"] == "L"
    assert preview["choices_required"]["photos"] is True
    archived_email = next(row["id"] for row in preview["emails"] if row["email"] == "other@example.com")
    archived_phone = next(row["id"] for row in preview["phones"] if row["number"] == "222")
    archived_address = next(row["id"] for row in preview["addresses"] if row["address_id"] == work.id)
    archived_photo = next(row["id"] for row in preview["photos"] if row["person_id"] == archived)
    choices = required_choices(preview)
    choices["custom_fields"][str(field.id)] = "archived"
    choices["primary_email_id"] = archived_email
    choices["primary_phone_id"] = archived_phone
    choices["primary_address_id"] = archived_address
    choices["photo_ids"] = [archived_photo]
    merge.apply(survivor, archived, preview["token"], choices, None)
    db.expire_all()
    kept_custom = db.scalar(select(CustomFieldValue).where(
        CustomFieldValue.entity_id == survivor, CustomFieldValue.field_id == field.id,
    ))
    assert kept_custom.value_text == "L"
    assert db.scalar(select(PersonEmail).where(PersonEmail.is_primary.is_(True))).email == "other@example.com"
    assert db.scalar(select(PersonPhone).where(PersonPhone.is_primary.is_(True))).number == "222"
    assert db.scalar(select(PeopleAddress).where(PeopleAddress.is_primary.is_(True))).address_id == work.id
    photos = list(db.scalars(select(PersonImage).where(PersonImage.person_id == survivor)))
    assert [row.image_id for row in photos] == [second_image.id]


def test_http_merge_denies_other_roles_and_commits_for_superadmin(portal):
    client, _engine, (_admin, lydia, _maya, noah), _aid = portal
    client.app.include_router(person.router, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(client, "admin@example.com")
    office, _ = sign_in(client, "maya@example.com")
    pair = {"survivor_id": lydia, "archived_id": noah}
    assert client.post("/people/merge/preview", json=pair).status_code == 401
    assert client.post("/people/merge/preview", json=pair, headers=office).status_code == 403
    preview = client.post("/people/merge/preview", json=pair, headers=admin)
    assert preview.status_code == 200, preview.text
    assert preview.headers["cache-control"] == "private, no-store"
    body = preview.json()
    assert "fields" in body and "emails" in body and "custom_fields" in body
    token = body["token"]
    payload = {**pair, "token": token, "choices": required_choices(body)}
    assert client.post("/people/merge", json=payload, headers=office).status_code == 403
    missing = client.post("/people/merge", json={**pair, "token": token, "choices": {"fields": {}}}, headers=admin)
    assert missing.status_code == 422
    result = client.post("/people/merge", json=payload, headers=admin)
    assert result.status_code == 200, result.text
    assert result.json() == {"person_id": lydia, "archived_person_id": noah}
    assert client.post(f"/people/{noah}/restore", headers=admin).status_code == 409
