from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from src.app.access.ministry import coordinator_groups, roster_ids
from src.app.access.router import PolicyInput, update_policy, ministry_policies
from src.app.access.service import get_person_access, scopes_for, set_person_roles
from src.app.departments.models.database.models import AppRole, Department, RoleAssignment, DepartmentPerson
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.rosters.router import require_roster
from test_roles import ctx, actor, role


def test_coordinator_scope_is_bound_to_granting_ministry_even_with_other_memberships(ctx):
    db, admin, person = ctx
    db.info["notification_actor"] = admin.id
    user = SimpleNamespace(person_id=person.id, user_id=None)
    for mid, key in enumerate(["service-leading", "worship", "hospitality"], 1):
        db.add(Department(id=mid, name=key, ministry_key=key, roster_enabled=True))
        db.flush()
        db.add(Group(id=mid, name=key, department_id=mid))
    db.add(AppRole(id=1, kind="ministry_leader", department_id=1, name="Organiser"))
    db.flush()
    db.add(RoleAssignment(person_id=person.id, role_id=1, scope_key="ministry"))
    db.add(GroupMembership(person_id=person.id, group_id=2))
    db.commit()
    for row in ministry_policies(db, actor(admin)):
        if row["active"]:
            update_policy(
                row["key"],
                PolicyInput(revision=0, leader=row["suggested_leader"], member=row["suggested_member"]),
                db,
                actor(admin),
            )
    assert coordinator_groups(db, person.id) == {1}
    assert roster_ids(db, person.id, write=True) == {1}
    assert roster_ids(db, person.id) == {1, 2}
    assert require_roster(db, user, 1, write=True)[1]
    assert not require_roster(db, user, 2)[1]
    for mid in [2, 3]:
        with pytest.raises(HTTPException) as exc:
            require_roster(db, user, mid, write=True)
        assert exc.value.status_code == 403
    with pytest.raises(HTTPException):
        require_roster(db, user, 3)
    assert not scopes_for(db, person.id, "services.edit")
    update_policy("service-leading", PolicyInput(revision=1, leader=[], member=[]), db, actor(admin))
    # Optional grants may change, but the position remains authoritative.
    assert roster_ids(db, person.id, write=True) == {1}
    db.delete(db.scalar(select(RoleAssignment).where(RoleAssignment.person_id == person.id)))
    db.commit()
    assert not roster_ids(db, person.id, write=True)


def test_inheritance_is_live_and_ordinary_members_cannot_grant_themselves_access(ctx):
    db, admin, person = ctx
    db.info["notification_actor"] = admin.id
    db.add(Department(id=10, name="Sundays", ministry_key="service-leading"))
    db.add(Group(id=10, name="Morning", department_id=10))
    db.commit()
    planner = role(db, "service-leader")
    set_person_roles(db, actor(admin), person.id, [role(db, "preacher").id])
    payload = PolicyInput(revision=0, leader=[], member=[planner.id])
    update_policy("service-leading", payload, db, actor(admin))
    with pytest.raises(HTTPException) as stale:
        update_policy("service-leading", payload, db, actor(admin))
    assert stale.value.status_code == 409
    with pytest.raises(HTTPException):
        set_person_roles(db, actor(admin), person.id, [role(db, "ministry-coordinator").id])
    db.info.pop("notification_actor")
    db.add(GroupMembership(group_id=10, person_id=person.id))
    with pytest.raises(HTTPException):
        db.commit()
    db.rollback()
    db.info["notification_actor"] = admin.id
    db.add(Group(id=11, name="Evening", department_id=10))
    direct = GroupMembership(group_id=11, person_id=person.id)
    membership = GroupMembership(group_id=10, person_id=person.id)
    db.add_all([membership, direct])
    db.commit()
    details = get_person_access(db, person.id)
    assert len(details.ministry_sources) == 2
    assert [r.id for r in details.roles].count(planner.id) == 1
    assert planner.id not in details.role_ids
    membership.status = "inactive"
    db.commit()
    assert scopes_for(db, person.id, "services.edit") == {"global"}
    db.delete(direct)
    db.commit()
    assert not scopes_for(db, person.id, "services.edit")
    assert scopes_for(db, person.id, "sermons.edit") == {"own"}


def test_privileged_mappings_and_custom_types(ctx):
    from src.app.departments.ministry_types import BUILTIN_TYPES

    db, admin, person = ctx
    db.add(Department(name="Tea", ministry_key="custom:tea", custom_type_label="Tea"))
    db.commit()
    rows = ministry_policies(db, actor(admin))
    assert {r["key"] for r in rows} == set(BUILTIN_TYPES) | {"custom:tea"}
    for row in rows:
        assert row["suggested_leader"] == [role(db, "ministry-coordinator").id]
        assert role(db, "ministry-member").id in row["suggested_member"]
    with pytest.raises(HTTPException) as e:
        update_policy(
            "custom:tea", PolicyInput(revision=0, member=[role(db, "superadmin").id], leader=[]), db, actor(admin)
        )
    assert e.value.status_code == 422
    with pytest.raises(HTTPException) as e:
        ministry_policies(db, SimpleNamespace(person_id=person.id))
    assert e.value.status_code == 403
    update_policy(
        "custom:tea", PolicyInput(revision=0, member=[role(db, "team-member").id], leader=[]), db, actor(admin)
    )
    db.info["notification_actor"] = admin.id
    ministry = db.scalar(select(Department).where(Department.ministry_key == "custom:tea"))
    db.add(DepartmentPerson(department_id=ministry.id, person_id=person.id))
    db.commit()
    assert scopes_for(db, person.id, "services.view") == {"assigned", "team"}
    ministry.active = False
    db.commit()
    assert not scopes_for(db, person.id, "services.view")
