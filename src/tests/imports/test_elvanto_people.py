from datetime import date

import pytest
from fastapi import Depends
from sqlalchemy.orm import Session

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import enforce_access
from src.app.audit.daos.auditDAO import ImportDAO
from src.app.imports.routers.importer import router
from src.app.people.models.database.models import (
    Address, Household, PeopleCategory, Person, PersonCategoryLink, PersonRelationship,
)
from src.app.users.models.database.models import User
from src.tests.users.test_account_lifecycle import portal, sign_in


@pytest.fixture
def importer(portal):
    client, engine, *_ = portal
    client.app.include_router(router, dependencies=[Depends(enforce_access)])
    headers, _ = sign_in(client, "admin@example.com")

    def post(payload, auth=headers):
        return client.post("/imports/elvanto", json=payload, headers=auth)

    return client, engine, post


def test_elvanto_api_shaped_payload_retains_profile_and_family_without_privilege_grant(importer):
    _, engine, post = importer
    data = {
        "categories": [{"id": "directory", "name": "Church directory"}],
        "people": [
            {"id": "child", "firstname": "Synthetic Child", "family_id": 83,
             "family_relationship": "Child", "category_id": "directory", "contact": 1,
             "archived": 0, "volunteer": 0, "birthday": "2019-06-11"},
            {"id": "main", "firstname": "Synthetic Primary", "lastname": "Fixture",
             "family_id": 83, "family_relationship": "Primary Contact", "category_id": "directory",
             "email": "primary@example.org", "phone": "0110000000", "mobile": "0710000000",
             "home_address": "12 Church Street", "home_city": "Cape Town",
             "mailing_address": "PO Box 100", "mailing_postcode": "8001",
             "archived": 1, "contact": 0, "volunteer": 1, "status": "Suspended", "suspended": 1,
             "admin": 1, "access_permissions": ["Super Admin"], "security_code": "never echo me"},
            {"id": "spouse", "firstname": "Synthetic Spouse", "family_id": 83,
             "family_relationship": "Spouse"},
        ],
    }
    for action in ("created", "updated"):
        response = post(data)
        assert response.status_code == 200, response.text
        report = response.json()
        assert report["people"][action] == 3
        assert not report["people"]["errors"]
        assert "never echo me" not in response.text
        assert "Super Admin" not in response.text

    with Session(engine) as db:
        dao = ImportDAO(db)
        leader_ref = dao.get_reference("elvanto", "person", "main")
        leader = db.get(Person, leader_ref.entity_id)
        child = db.get(Person, dao.get_reference("elvanto", "person", "child").entity_id)
        spouse = db.get(Person, dao.get_reference("elvanto", "person", "spouse").entity_id)
        family = db.query(Household).filter_by(leader_id=leader.id).one()
        assert {person.id for person in family.people} == {leader.id, child.id, spouse.id}
        assert {(r.related_person_id, r.relationship_type) for r in leader.relationships_out} == {
            (child.id, "parent"), (spouse.id, "spouse"),
        }
        assert not spouse.relationships_out  # Don't infer another parent.
        assert [item.category.name for item in child.category_links] == ["Church directory"]
        assert {item.address.type for item in leader.addresses} == {"home", "postal"}
        assert {(row.phone_type, row.number) for row in leader.phones} == {
            ("home", "0110000000"), ("mobile", "0710000000"),
        }
        assert leader.mobile_number == "0710000000"
        assert leader.archived_at is not None and leader.lifecycle_status == "archived"
        assert leader.volunteer_status == "volunteer"
        assert child.date_of_birth == date(2019, 6, 11) and child.lifecycle_status != "archived"
        assert child.volunteer_status == "not_volunteering"
        source = leader_ref.raw_payload
        assert (source["contact"], source["volunteer"], source["archived"], source["status"]) == (
            False, True, True, "Suspended",
        )
        assert "security_code" not in source
        assert db.query(User).filter_by(person_id=leader.id).count() == 0
        assert db.query(PersonRole).filter_by(person_id=leader.id).count() == 0
        assert db.query(PersonRelationship).filter_by(person_id=leader.id).count() == 2


def test_reimport_replaces_only_import_owned_category_and_does_not_promote_contacts(importer):
    _, engine, post = importer
    first = post({
        "categories": [{"id": "old", "name": "Original"}, {"id": "new", "name": "New"}],
        "people": [{"id": "ext", "firstname": "Test", "category_id": "old", "contact": True,
                    "archived": False, "status": "Suspended", "lifecycle_status": "regular_attender"}],
    })
    assert first.status_code == 200 and not first.json()["people"]["errors"]
    with Session(engine) as db:
        p = db.get(Person, ImportDAO(db).get_reference("elvanto", "person", "ext").entity_id)
        local = PeopleCategory(name="A Flocki-only tag")
        db.add(PersonCategoryLink(person=p, category=local))
        db.commit()
    for category in ("unseen", "new", "new"):
        response = post({"people": [{"id": "ext", "firstname": "Test", "category_id": category,
                                    "unknown_column": "private test value"}]})
        assert response.status_code == 200
        codes = {warning["code"] for warning in response.json()["warnings"]}
        assert ("person_category_unknown" in codes) == (category == "unseen")
        assert "unmapped_person_field" in codes
        assert "private test value" not in response.text
        with Session(engine) as db:
            ref = ImportDAO(db).get_reference("elvanto", "person", "ext")
            p = db.get(Person, ref.entity_id)
            expected = "Original" if category == "unseen" else "New"
            assert {link.category.name for link in p.category_links} == {expected, "A Flocki-only tag"}
            assert p.lifecycle_status == "regular_attender"
            assert ref.raw_payload["contact"] is True


def test_ambiguous_or_addressless_families_are_reported_not_guessed(importer):
    _, engine, post = importer
    result = post({"people": [
        {"id": "one", "firstname": "One", "family_id": 24, "family_relationship": "Spouse"},
        {"id": "two", "firstname": "Two", "family_id": 25, "family_relationship": "Primary Contact"},
    ]})
    assert result.status_code == 200, result.text
    assert result.json()["people"]["created"] == 2
    assert {warning["code"] for warning in result.json()["warnings"]} == {
        "family_primary_unavailable", "household_address_required",
    }
    with Session(engine) as db:
        assert db.query(Household).count() == 0
        assert db.query(PersonRelationship).count() == 0
        assert db.query(Address).filter_by(street="").count() == 0


@pytest.mark.parametrize("protected", [{"home_address": "12 Church Street"}, {"pastoral_notes": "Restricted note"}])
def test_importer_cannot_write_protected_people_fields_without_matching_permission(importer, protected):
    client, engine, post = importer
    with Session(engine) as db:
        person = db.query(Person).filter_by(first_name="Maya").one()
        role = Role(key="import_only", name="Import only", name_key="import only",
                    grants=[RoleGrant(permission="imports.create", scope="global")])
        db.add(role)
        db.flush()
        db.add(PersonRole(person_id=person.id, role_id=role.id))
        db.commit()
    limited, _ = sign_in(client, "maya@example.com")
    safe = {"id": "okay", "firstname": "Allowed"}
    assert post({"people": [safe]}, auth=limited).status_code == 200
    refused = {"id": "blocked", "firstname": "Blocked", **protected}
    assert post({"people": [refused]}, auth=limited).status_code == 403
    with Session(engine) as db:
        assert ImportDAO(db).get_reference("elvanto", "person", "blocked") is None


def test_corrected_source_archive_status_restores_only_source_archived_person(importer):
    _, engine, post = importer

    def send(**extra):
        payload = {"id": "source-row", "firstname": "Synthetic Status", **extra}
        reply = post({"people": [payload]})
        assert reply.status_code == 200 and not reply.json()["people"]["errors"], reply.text

    send(lifecycle_status="regular_attender", archived=False)
    send(archived=True, status="Active")
    send(archived=False, status="Suspended")
    with Session(engine) as db:
        ref = ImportDAO(db).get_reference("elvanto", "person", "source-row")
        p = db.get(Person, ref.entity_id)
        assert p.archived_at is None and p.lifecycle_status == "regular_attender"
        assert ref.raw_payload["status"] == "Suspended"
        p.lifecycle_status = "archived"
        db.commit()
    send(archived=False)
    with Session(engine) as db:
        ref = ImportDAO(db).get_reference("elvanto", "person", "source-row")
        assert db.get(Person, ref.entity_id).lifecycle_status == "archived"

def test_malformed_import_does_not_return_the_original_people_record(importer):
    _, _, post = importer
    response = post({"people": [{"firstname": "Do not repeat this name", "home_address": "Private fixture"}]})
    assert response.status_code == 422
    assert response.headers.get("cache-control") == "private, no-store"
    assert response.json()["detail"][0]["loc"] == ["body", "people", 0, "external_id"]
    assert "Do not repeat this name" not in response.text and "Private fixture" not in response.text
