import pytest

from src.app.access.group_scope import study_groups
from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.access.models import PersonRole, Role
from src.app.access.policy import enforce_access
from src.app.departments.models.database.models import Department
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.groups.routers import group
from src.app.people.models.database.models import Address, Household, PeopleAddress, Person
from src.app.people.routers import address, household, person
from src.app.seed import ReferenceSeed
from src.tests.users.test_account_lifecycle import portal, sign_in


def test_two_main_leaders_share_only_current_study_access(portal):
    client, engine, (admin, target, viewer, outside), _ = portal
    for router in (group.router, person.router, household.router, address.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        ministry = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        study = Group(name="Tuesday", department_id=ministry.id)
        other_study = Group(name="Thursday", department_id=ministry.id)
        home = Address(type="home", street="Private Street", city="Midrand", country="South Africa")
        db.add_all([study, other_study, home])
        db.flush()
        group_id = study.id
        main = db.scalar(select(GroupRole).where(GroupRole.designation == "main-leader"))
        member = db.scalar(select(GroupRole).where(GroupRole.name == "Member"))
        # A legacy title must survive an upgrade without being promoted.
        assistant = GroupRole(name="Assistant leader", is_leader=True)
        db.add(assistant)
        db.flush()
        for pid, role in [(admin, main), (viewer, main), (target, member)]:
            db.add(GroupMembership(group_id=study.id, person_id=pid, role_id=role.id))
        for pid, role in [(viewer, assistant), (outside, member)]:
            db.add(GroupMembership(group_id=other_study.id, person_id=pid, role_id=role.id))
        db.add(PeopleAddress(person_id=target, address_id=home.id))
        db.add(PeopleAddress(person_id=outside, address_id=home.id))
        family = Household(leader_id=target, address=home, people=[db.get(Person, target)])
        db.add(family)
        db.commit()
        assert study_groups(db, admin) == study_groups(db, viewer) == {study.id}
        hid = family.id

    auth, _ = sign_in(client, "maya@example.com")
    path = f"/people/{target}/home-address"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=auth).json()["street"] == "Private Street"
    assert client.get(f"/people/{outside}/home-address", headers=auth).status_code == 403
    assert client.request("PUT", path, headers=auth, json={"street": "New Street", "country": "South Africa"}).status_code == 204
    assert client.get(path, headers=auth).json()["street"] == "New Street"
    assert client.post(f"/groups/{group_id}/members", headers=auth, json={"person_id": outside, "role_name": "Leader"}).status_code == 403

    with Session(engine) as db:
        assert db.get(Household, hid).address.street == "Private Street"
        link = db.scalar(select(GroupMembership).where(GroupMembership.person_id == viewer, GroupMembership.group_id == group_id))
        link.status = "inactive"
        office = db.scalar(select(Role).where(Role.key == "church-office"))
        db.add(PersonRole(role_id=office.id, person_id=viewer))
        db.commit()
    assert client.get(path, headers=auth).status_code == 403
    assert client.request("PUT", path, headers=auth, json={"street":"Denied","country":"ZA"}).status_code == 403
    profile = client.get(f"/people/{target}", headers=auth)
    assert profile.status_code == 200, profile.text
    assert "Private Street" not in profile.text and "New Street" not in profile.text
    family = client.get(f"/households/{hid}", headers=auth)
    assert family.status_code == 200 and "Private Street" not in family.text
    assert client.get("/addresses", headers=auth).status_code == 403


@pytest.mark.parametrize("office", ["elder", "deacon"])
def test_office_designation_before_account_and_revocation(portal, office):
    client, engine, (_, target, _, _), _ = portal
    client.app.include_router(group.router, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(client, "admin@example.com")
    with Session(engine) as db:
        role_id = db.scalar(select(Role.id).where(Role.key == office))
        ReferenceSeed(db).seed()
        study = Group(name="Tuesday")
        db.add(study)
        db.commit()
        gid = study.id
    role_url = f"/access/people/{target}/roles"
    assert client.request("PUT", role_url, headers=admin, json={"role_ids":[role_id]}).status_code == 200
    invite = client.post("/access/invites", headers=admin, json={"email":"elder@example.com","person_id":target}).json()
    password = "a long local test password"
    assert client.post("/auth/accept-invite", json={"token":invite["token"], "password":password}).status_code == 204
    auth, _ = sign_in(client, "elder@example.com", password)
    members = f"/groups/{gid}/members"
    assert client.post(members, headers=auth, json={"person_id":target,"role_name":"Leader"}).status_code == 201
    assert client.post("/access/invites", headers=auth, json={"email":"other@example.com","person_id":target}).status_code == 403
    assert client.request("PUT", role_url, headers=admin, json={"role_ids":[]}).status_code == 200
    assert client.delete(f"{members}/{target}", headers=auth).status_code == 403


def test_group_administrator_cannot_assign_in_another_group(portal):
    from src.app.departments.models.database.models import AppRole, RoleAssignment

    client, engine, (_, target, viewer, _), _ = portal
    client.app.include_router(group.router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        own, other = Group(name="Tuesday"), Group(name="Thursday")
        role = AppRole(name="Group Administrator", kind="group_administrator")
        db.add_all([own, other, role])
        db.flush()
        db.add(RoleAssignment(person_id=viewer, group_id=own.id, role_id=role.id, scope_key=f"group:{own.id}"))
        db.commit()
        own_id, other_id = own.id, other.id
    auth, _ = sign_in(client, "maya@example.com")
    payload = {"person_id":target, "role_name":"Leader"}
    assert client.post(f"/groups/{own_id}/members", headers=auth, json=payload).status_code == 201
    assert client.post(f"/groups/{other_id}/members", headers=auth, json=payload).status_code == 403
    assert client.post(f"/groups/{other_id}/administrators", headers=auth, json=payload).status_code == 403
    assert client.get(f"/groups/{other_id}", headers=auth).status_code == 403
    assert client.get(f"/groups/{own_id}", headers=auth).status_code == 200
