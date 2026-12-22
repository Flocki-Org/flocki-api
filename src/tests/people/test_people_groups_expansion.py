import datetime

import pytest
from fastapi_pagination import Params
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.app.audit.daos.auditDAO import AuditDAO, ImportDAO
from src.app.customfields.daos.customFieldDAO import CustomFieldDAO
from src.app.customfields.models.fields import CreateCustomField, CustomFieldOptionInput, CustomFieldValueInput
from src.app.customfields.services.customFieldService import CustomFieldService
from src.app.customfields.validation import CustomFieldValidationError, normalise_custom_value
from src.app.database import Base
from src.app.departments.daos.departmentDAO import DepartmentDAO
from src.app.departments.daos.roleDAO import RoleDAO
from src.app.departments.services.departmentService import (
    DepartmentCycleException,
    DepartmentGroupInput,
    DepartmentInput,
    DepartmentPersonInput,
    DepartmentService,
    DepartmentUpdate,
)
from src.app.groups.daos.groupDAO import GroupDAO
from src.app.groups.services.groupService import (
    AddGroupMember,
    CreateGroup,
    DuplicateMembershipException,
    GroupCategoryInput,
    GroupInUseException,
    GroupService,
)
from src.app.imports.models.bundle import ImportBundle, ImportHousehold, ImportPerson
from src.app.imports.services.importService import ImportService
from src.app.media.factories.mediaFactory import MediaFactory
from src.app.model_registry import import_all_models
from src.app.people.daos.addressDAO import AddressDAO
from src.app.people.daos.categoryDAO import CategoryDAO
from src.app.people.daos.householdDAO import HouseholdDAO
from src.app.people.daos.peopleDAO import PeopleDAO
from src.app.people.factories.addressFactory import AddressFactory
from src.app.people.factories.householdFactory import HouseholdFactory
from src.app.people.factories.peopleFactory import PeopleFactory
from src.app.people.models.contacts import CategoryInput, PersonEmailInput, PersonPhoneInput, EmergencyContactInput
from src.app.people.models.database.models import Address, Person
from src.app.people.models.household import CreateHousehold
from src.app.people.models.people import CreatePerson, UpdatePerson
from src.app.people.models.search import PeopleSearchFilters
from src.app.people.services.categoryService import CategoryService
from src.app.people.services.householdService import (
    HouseholdService,
    LeaderMustBeMemberOfHouseholdException,
    UnableToRemoveLeaderFromHouseholdException,
)
from src.app.people.services.householdUtils import HouseholdUtils
from src.app.people.services.peopleService import DuplicateRelationshipException, PeopleService


@pytest.fixture()
def services():
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    people_factory = PeopleFactory(address_factory=AddressFactory(), media_factory=MediaFactory())
    household_factory = HouseholdFactory(people_factory=people_factory, media_factory=MediaFactory())
    people_dao = PeopleDAO(db)
    address_dao = AddressDAO(db)
    household_dao = HouseholdDAO(db)
    category_dao = CategoryDAO(db)
    custom_fields = CustomFieldService(dao=CustomFieldDAO(db))
    people = PeopleService(
        peopleDAO=people_dao,
        addressDAO=address_dao,
        people_factory=people_factory,
        household_DAO=household_dao,
        household_utils=HouseholdUtils(),
        category_dao=category_dao,
        custom_field_service=custom_fields,
        audit_dao=AuditDAO(db),
    )
    households = HouseholdService(
        household_DAO=household_dao,
        household_factory=household_factory,
        peopleDAO=people_dao,
        people_factory=people_factory,
        address_DAO=address_dao,
        household_utils=HouseholdUtils(),
        media_factory=MediaFactory(),
    )
    role_dao = RoleDAO(db)
    department_dao = DepartmentDAO(db)
    group_dao = GroupDAO(db)
    groups = GroupService(
        group_dao=group_dao,
        people_dao=people_dao,
        people_factory=people_factory,
        address_dao=address_dao,
        role_dao=role_dao,
        department_dao=department_dao,
    )
    departments = DepartmentService(
        department_dao=department_dao,
        people_dao=people_dao,
        group_dao=group_dao,
        role_dao=role_dao,
    )
    importer = ImportService(
        db=db,
        import_dao=ImportDAO(db),
        people_factory=people_factory,
        custom_field_service=custom_fields,
        group_service=groups,
    )
    yield {
        "db": db,
        "people": people,
        "households": households,
        "groups": groups,
        "departments": departments,
        "categories": CategoryService(category_dao=category_dao),
        "fields": custom_fields,
        "importer": importer,
    }
    db.close()


def test_custom_field_types_are_validated():
    assert normalise_custom_value("text", "hello")["value_text"] == "hello"
    assert normalise_custom_value("long_text", "a" * 2000)["value_text"].startswith("a")
    assert normalise_custom_value("number", "12")["value_number"] == 12
    assert normalise_custom_value("decimal", "1.5")["value_decimal"] == pytest.approx(1.5)
    assert normalise_custom_value("date", "2020-01-02")["value_date"] == datetime.date(2020, 1, 2)
    assert normalise_custom_value("boolean", "yes")["value_bool"] is True
    assert normalise_custom_value("single_select", "S", ["S", "M"])["value_text"] == "S"
    assert normalise_custom_value("multi_select", ["S", "M"], ["S", "M"])["value_json"] == ["S", "M"]
    assert normalise_custom_value("url", "https://example.com")["value_text"] == "https://example.com"
    assert normalise_custom_value("email", "person@example.com")["value_text"] == "person@example.com"
    assert normalise_custom_value("phone", "+27111222333")["value_text"] == "+27111222333"
    with pytest.raises(CustomFieldValidationError):
        normalise_custom_value("single_select", "XL", ["S"])
    with pytest.raises(CustomFieldValidationError):
        normalise_custom_value("email", "not-an-email")
    with pytest.raises(CustomFieldValidationError):
        normalise_custom_value("boolean", "", required=True)


def test_minimal_and_full_person_partial_update_archive_and_search(services):
    people = services["people"]
    minimal = people.create_person(CreatePerson(preferred_name="Sam"))
    assert minimal.preferred_name == "Sam"
    assert minimal.first_name is None

    category = services["categories"].create(CategoryInput(name="Volunteers", colour="#112233"))
    field = services["fields"].create(CreateCustomField(
        name="Shirt size",
        field_type="single_select",
        options=[CustomFieldOptionInput(value="S"), CustomFieldOptionInput(value="M")],
    ))
    full = people.create_person(CreatePerson(
        first_name="Ada",
        preferred_name="A",
        middle_name="Augusta",
        last_name="Lovelace",
        title="Ms",
        gender="female",
        marital_status="married",
        date_of_birth=datetime.date(1990, 12, 10),
        marriage_date=datetime.date(2015, 6, 1),
        biography="Mathematician",
        lifecycle_status="member",
        membership_status="member",
        occupation="Engineer",
        emails=[PersonEmailInput(email="ada@example.com", is_primary=True)],
        phones=[PersonPhoneInput(number="0820000000", phone_type="mobile", is_primary=True)],
        emergency_contacts=[EmergencyContactInput(name="Charles", phone="0830000000")],
        category_ids=[category.id],
        custom_fields=[CustomFieldValueInput(field_id=field.id, value="M")],
    ))
    assert full.email == "ada@example.com"
    assert full.categories[0].name == "Volunteers"
    assert full.custom_fields[0].value == "M"
    assert len(full.phones) == 1

    updated = people.update_person(full.id, UpdatePerson(id=full.id, occupation="Analyst"))
    assert updated.occupation == "Analyst"
    assert updated.email == "ada@example.com"
    assert updated.last_name == "Lovelace"

    archived = people.archive_person(full.id, reason="moved")
    assert archived.lifecycle_status == "archived"
    assert archived.archived_at is not None
    restored = people.restore_person(full.id)
    assert restored.lifecycle_status == "member"
    assert restored.archived_at is None

    page = people.get_all(Params(page=1, size=10), PeopleSearchFilters(last_name="Love", category_ids=[category.id]))
    assert [person.id for person in page.items] == [full.id]
    birthdays = people.report("birthdays", days=370)
    assert full.id in [person.id for person in birthdays]


def test_household_leader_members_and_relationships(services):
    people = services["people"]
    households = services["households"]
    db = services["db"]
    leader = people.create_person(CreatePerson(first_name="Alex", last_name="Ng"))
    spouse = people.create_person(CreatePerson(first_name="Blake", last_name="Ng"))
    child = people.create_person(CreatePerson(first_name="Casey", last_name="Ng"))
    address = Address(type="home", street_number="1", street="Main", suburb="Town", city="City", postal_code="0001")
    db.add(address)
    db.commit()

    household = households.add_household(CreateHousehold(
        leader_id=leader.id,
        people_ids=[leader.id],
        address_id=address.id,
        name="Ng household",
        notes="Corner house",
    ))
    assert household.name == "Ng household"
    assert household.leader.id == leader.id

    households.add_member(household.id, spouse.id)
    with pytest.raises(LeaderMustBeMemberOfHouseholdException):
        households.set_leader(household.id, child.id)
    households.set_leader(household.id, spouse.id)
    with pytest.raises(UnableToRemoveLeaderFromHouseholdException):
        households.remove_member(household.id, spouse.id)
    households.remove_member(household.id, leader.id)

    people.add_relationship(leader.id, spouse.id, "spouse")
    outgoing = people.relationships(leader.id)
    incoming = people.relationships(spouse.id)
    assert outgoing[0].relationship_type == "spouse"
    assert incoming[0].relationship_type == "spouse"
    assert incoming[0].direction == "incoming"
    with pytest.raises(DuplicateRelationshipException):
        people.add_relationship(spouse.id, leader.id, "spouse")
    with pytest.raises(DuplicateRelationshipException):
        people.add_relationship(leader.id, leader.id, "sibling")


def test_groups_membership_roles_archive_and_departments(services):
    people = services["people"]
    groups = services["groups"]
    departments = services["departments"]
    person = people.create_person(CreatePerson(first_name="Drew", last_name="Pillay"))
    other = people.create_person(CreatePerson(first_name="Erin", last_name="Pillay"))
    category = groups.create_category(GroupCategoryInput(name="Bible study", colour="#336699"))
    group = groups.create(CreateGroup(
        name="Tuesday study",
        category_id=category.id,
        leader_person_id=person.id,
    ))
    assert group.leaders[0].person.id == person.id
    groups.add_member(group.id, AddGroupMember(person_id=other.id, role_name="Member"))
    with pytest.raises(DuplicateMembershipException):
        groups.add_member(group.id, AddGroupMember(person_id=other.id, role_name="Member"))
    person_groups = groups.groups_for_person(person.id)
    assert person_groups[0]["group_name"] == "Tuesday study"
    assert person_groups[0]["role"] == "Leader"
    with pytest.raises(GroupInUseException):
        groups.delete(group.id)
    archived = groups.archive(group.id)
    assert archived.status == "archived"
    restored = groups.restore(group.id)
    assert restored.status == "active"

    parent = departments.create(DepartmentInput(name="Children's Ministry"))
    child = departments.create(DepartmentInput(name="Sunday School", parent_id=parent.id))
    departments.add_person(child.id, DepartmentPersonInput(person_id=person.id))
    with pytest.raises(DepartmentCycleException):
        departments.update(parent.id, DepartmentUpdate(parent_id=child.id))


def test_ministry_leader_role_is_separate_from_group_membership(services):
    people = services["people"]
    groups = services["groups"]
    departments = services["departments"]
    jane = people.create_person(CreatePerson(first_name="Jane", last_name="Leader"))
    ministry = departments.create(DepartmentInput(
        name="Worship Ministry", ministry_type="worship",
        leader_person_id=jane.id,
        group_names=["Band"],
    ))
    assert departments.ministries_for_person(jane.id).ministries[0].responsibilities == ["Coordinator"]
    assert ministry.leaders[0].person_id == jane.id
    assert [group.name for group in ministry.groups] == ["Band"]

    departments.update(ministry.id, DepartmentUpdate(name="Worship"))
    loose = groups.create(CreateGroup(name="Unassigned team"))
    assert loose.ministry is None
    assigned = departments.add_group(ministry.id, DepartmentGroupInput(group_id=loose.id))
    assert {group.name for group in assigned.groups} == {"Band", "Unassigned team", "All Worship Members"}
    assert groups.members(loose.id) == []

    groups.add_administrator(loose.id, jane.id)
    assert groups.members(loose.id) == []
    band = next(group for group in departments.get(ministry.id).groups if group.name == "Band")
    assert band.members == []
    assigned_group = next(group for group in departments.get(ministry.id).groups if group.name == "Unassigned team")
    assert assigned_group.members == []
    groups.add_member(loose.id, AddGroupMember(person_id=jane.id, role_name="Member"))
    with_member = next(group for group in departments.get(ministry.id).groups if group.name == "Unassigned team")
    assert with_member.members[0].person_id == jane.id
    assert with_member.members[0].role is None
    assert groups.administrators(loose.id)[0].person.id == jane.id
    involvement = departments.ministries_for_person(jane.id)
    assert len(involvement.ministries) == 1
    assert set(involvement.ministries[0].responsibilities) == {"Coordinator", "Worship team member"}


def test_import_is_idempotent(services):
    importer = services["importer"]
    db = services["db"]
    bundle = ImportBundle(people=[
        ImportPerson(
            external_id="elv-1",
            first_name="Ada",
            last_name="Lovelace",
            email="ada@example.com",
            external_image_url="https://cdn.example/ada.jpg",
            unknown_note="keep me",
        ),
    ])
    first = importer.import_bundle(bundle)
    second = importer.import_bundle(bundle)
    assert first["people"]["created"] == 1
    assert second["people"]["updated"] == 1
    assert second["people"]["created"] == 0
    assert db.query(Person).count() == 1
    imported = db.query(Person).one()
    assert imported.external_image_url == "https://cdn.example/ada.jpg"
    view = services["people"].get_by_id(imported.id)
    assert view.external_image_url == "https://cdn.example/ada.jpg"
    assert view.profile_image is None


def test_elvanto_household_address_imports_and_updates(services):
    importer = services["importer"]
    db = services["db"]
    people = [ImportPerson(external_id="p1", first_name="Ada", last_name="Lovelace")]
    importer.import_bundle(ImportBundle(people=people, households=[
        ImportHousehold(
            external_id="h1",
            name="Lovelace household",
            leader_external_id="p1",
            address={
                "address": "12 Church Street",
                "address2": "Unit 3",
                "city": "Cape Town",
                "state": "Western Cape",
                "postcode": "8001",
                "country": "South Africa",
                "lat": -33.92,
                "lng": 18.42,
            },
        ),
    ]))
    address = db.query(Address).one()
    assert address.street_number == "12"
    assert address.street == "Church Street"
    assert address.unit == "Unit 3"
    assert address.city == "Cape Town"
    assert address.province == "Western Cape"
    assert float(address.latitude) == pytest.approx(-33.92)

    importer.import_bundle(ImportBundle(people=people, households=[
        ImportHousehold(
            external_id="h1",
            name="Lovelace household",
            leader_external_id="p1",
            address={
                "address": "14 Church Street",
                "city": "Cape Town",
                "state": "Western Cape",
                "postcode": "8001",
                "country": "South Africa",
            },
        ),
    ]))
    db.refresh(address)
    assert db.query(Address).count() == 1
    assert address.street_number == "14"
    # The old point belongs to number 12, so the new address waits for its own lookup.
    assert address.latitude is None and address.geocode_status == "pending"


def test_ministry_members_are_unique_across_active_groups(services):
    person = services["people"].create_person(CreatePerson(first_name="Alex", last_name="Member"))
    groups, departments = services["groups"], services["departments"]
    ministry = departments.create(DepartmentInput(name="Studies", group_names=["Tuesday", "Thursday"]))
    combined, first, second = ministry.groups
    assert combined.automatic and not combined.rosterable
    for study in (first, second):
        groups.add_member(study.id, AddGroupMember(person_id=person.id, role_name="Member"))
    assert [member.person_id for member in departments.get(ministry.id).members] == [person.id]
    groups.remove_member(first.id, person.id)
    assert [member.person_id for member in departments.get(ministry.id).members] == [person.id]
    groups.archive(second.id)
    assert departments.get(ministry.id).members == []


@pytest.mark.parametrize("gender", ["male", "female", None, "unknown", "other", "invalid"])
def test_gender_choices(gender):
    from pydantic import ValidationError
    from src.app.imports.models.bundle import ImportPerson
    from src.app.people.models.people import CreatePerson, UpdatePerson

    for model, fields in [(CreatePerson, {"first_name": "Sam"}), (UpdatePerson, {"id": 1}),
                          (ImportPerson, {"external_id": "1"})]:
        if gender in ("male", "female", None):
            assert model(gender=gender, **fields).gender == gender
        else:
            with pytest.raises(ValidationError, match="gender"):
                model(gender=gender, **fields)


def test_combined_group_is_a_live_audience_without_granting_access(services):
    from types import SimpleNamespace
    from sqlalchemy import select
    from src.app.departments.organisation import audience_ids, group_ids, group_members
    from src.app.domain_events.router import recipient_user_ids, person_targets, Access
    from src.app.groups.models.database.models import GroupMembership
    from src.app.people_flows.service import eligible
    from src.app.rosters.service import ministry_groups
    from src.app.users.models.database.models import User

    db, groups, departments = services["db"], services["groups"], services["departments"]
    ministry = departments.create(DepartmentInput(name="Worship Ministry", group_names=["A"]))
    a, = ministry.groups
    ministry = departments.add_group(ministry.id, DepartmentGroupInput(name="B", rosterable=False))
    combined, _, b = ministry.groups
    assert combined.name == "All Worship Members" and combined.automatic and not combined.rosterable
    assert set(db.scalars(ministry_groups(ministry.id))) == {a.id, b.id}
    for name in ("Sam", "Jess"):
        person = services["people"].create_person(CreatePerson(first_name=name))
        db.add(User(person_id=person.id, first_name=name))
        db.commit()
        groups.add_member(b.id, AddGroupMember(person_id=person.id))
    sam, jess = db.scalars(select(User).order_by(User.id)).all()
    groups.add_member(a.id, AddGroupMember(person_id=sam.person_id))
    cid = combined.id
    assert not db.scalar(select(GroupMembership.id).filter_by(group_id=cid))
    assert set(db.scalars(group_ids(sam.person_id))) == {a.id, b.id}
    assert set(db.scalars(audience_ids(sam.person_id))) == {a.id, b.id, cid}
    assert {m.person.id for m in groups.get(cid, include_members=True).members} == {sam.person_id, jess.person_id}
    assert departments.get(ministry.id).groups[0].member_count == 2
    assert all(cid in target["scope_ids"] for target in person_targets(db, Access(admin=True)))
    rule = SimpleNamespace(scope_id=None, target_kind="group", target_id=str(cid))
    assert list(recipient_user_ids(db, rule)) == [sam.id, jess.id]
    assert eligible(db, [f"group:{cid}", f"group:{a.id}"]) == {sam.id, jess.id}
    groups.remove_member(b.id, sam.person_id)
    assert len(groups.members(cid)) == 2
    groups.archive(a.id)
    assert list(db.scalars(group_members(cid))) == [jess.person_id]
    groups.restore(a.id)
    assert len(groups.members(cid)) == 2
    third = departments.add_group(ministry.id, DepartmentGroupInput(name="C"))
    assert len(third.groups) == 4 and third.groups[0].id == cid
    groups.add_member(third.groups[-1].id, AddGroupMember(person_id=sam.person_id))
    assert len(groups.members(cid)) == 2
    departments.remove_group(ministry.id, third.groups[-1].id)
    departments.remove_group(ministry.id, b.id)
    assert list(recipient_user_ids(db, rule)) == [sam.id]
    departments.update(ministry.id, DepartmentUpdate(name="Music"))
    assert groups.get(cid).name == "All Music Members"
    db.get(Person, sam.person_id).archived_at = datetime.datetime.now()
    db.commit()
    assert groups.members(cid) == []


def test_automatic_group_is_read_only_and_follows_its_parent(services):
    from fastapi import HTTPException
    from src.app.departments.services.departmentService import DepartmentInUseException
    from src.app.groups.services.groupService import UpdateGroup
    from src.app.groups.models.database.models import Group, GroupMembership

    db, groups, departments = services["db"], services["groups"], services["departments"]
    ministry = departments.create(DepartmentInput(name="Welcome", group_names=["Hosts", "Greeters"]))
    combined, first, second = ministry.groups
    gid = combined.id
    for change in (lambda: groups.update(gid, UpdateGroup(rosterable=True)),
                   lambda: groups.delete(gid, force=True), lambda: groups.archive(gid),
                   lambda: groups.add_member(gid, AddGroupMember(person_id=9)),
                   lambda: groups.remove_member(gid, 9)):
        with pytest.raises(HTTPException) as reason:
            change()
        assert reason.value.status_code == 409
    with pytest.raises(DepartmentInUseException):
        departments.remove_group(ministry.id, gid)
    db.add(GroupMembership(group_id=gid, person_id=9))
    with pytest.raises(HTTPException):
        db.flush()
    db.rollback()
    for group in (first, second):
        departments.remove_group(ministry.id, group.id)
    assert groups.get(gid).automatic
    departments.delete(ministry.id)
    assert db.get(Group, gid) is None
