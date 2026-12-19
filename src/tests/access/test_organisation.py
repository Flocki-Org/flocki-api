import pytest
from pydantic import ValidationError
from sqlalchemy import select

from src.app.access.ministry import coordinator_groups
from src.app.access.router import PolicyInput, update_policy
from src.app.access.service import get_person_access, scopes_for, set_person_roles
from src.app.departments.ministry_types import (
    ELDERSHIP,
    DIACONATE,
    SERVICE_LEADING,
    WORSHIP,
)
from src.app.departments.models.database.models import (
    Department,
    DepartmentPerson,
    AppRole,
    RoleAssignment,
)
from src.app.departments.organisation import belongs, functions
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people_flows.schemas import Definition
from src.app.people_flows.service import eligible
from src.app.rosters.router import ministry_people
from src.app.users.models.database.models import User
from test_roles import ctx, actor, role


@pytest.mark.parametrize(
    "key,grant",
    [
        (ELDERSHIP, "elder"),
        (DIACONATE, "deacon"),
        (SERVICE_LEADING, "service-leader"),
        (WORSHIP, "team-member"),
    ],
)
def test_accountless_members_and_independent_permission_grants(ctx, key, grant):
    db, admin, person = ctx
    ministry = Department(name="Renamable", ministry_key=key, roster_enabled=True)
    team = Group(name="A", department=ministry)
    db.add(team)
    db.commit()
    security = role(db, grant)
    set_person_roles(db, actor(admin), person.id, [security.id])
    assert not belongs(db, person.id, key)
    assert not functions(db, admin.person_id)
    assert not list(db.scalars(ministry_people(ministry.id)))
    set_person_roles(db, actor(admin), person.id, [])
    db.add(GroupMembership(group=team, person_id=person.id))
    db.commit()
    assert db.scalar(select(User).where(User.person_id == person.id)) is None
    assert belongs(db, person.id, key)
    assert list(db.scalars(ministry_people(ministry.id))) == [person]
    assert not get_person_access(db, person.id).roles
    ministry.name, team.name, security.name = (
        "New ministry",
        "New team",
        "Renamed permission bundle",
    )
    db.commit()
    assert belongs(db, person.id, key)
    record = get_person_access(db, person.id).responsibilities[0]
    assert record["group_name"] == "New team"
    assert (
        record["identity_label"]
        == {
            ELDERSHIP: "Elder",
            DIACONATE: "Deacon",
            SERVICE_LEADING: "Service leader",
            WORSHIP: "Worship team member",
        }[key]
    )
    assert not belongs(db, admin.person_id, key)
    assert not coordinator_groups(db, admin.person_id)


def test_group_gives_permissions_in_one_direction(ctx):
    db, admin, person = ctx
    db.info["notification_actor"] = admin.id
    team = Group(
        name="Church council",
        department=Department(name="Oversight", ministry_key=ELDERSHIP),
    )
    db.add(team)
    db.commit()
    elder = role(db, "elder")
    update_policy(
        ELDERSHIP,
        PolicyInput(revision=0, leader=[], member=[elder.id]),
        db,
        actor(admin),
    )
    set_person_roles(db, actor(admin), person.id, [role(db, "preacher").id])
    link = GroupMembership(group=team, person_id=person.id)
    db.add(link)
    db.commit()
    assert scopes_for(db, person.id, "people_flows.manage") == {"global"}
    link.status = "inactive"
    db.commit()
    assert not scopes_for(db, person.id, "people_flows.manage")
    assert scopes_for(db, person.id, "sermons.edit") == {"own"}
    assert not belongs(db, person.id, ELDERSHIP)


def test_recipient_resolution_never_reads_role_holders(ctx):
    db, admin, person = ctx
    team = Group(
        name="Elders", department=Department(name="Oversight", ministry_key=ELDERSHIP)
    )
    account = User(email="test@example.org", person_id=person.id, enabled=True)
    db.add_all([team, account])
    db.commit()
    targets = [f"group:{team.id}"]
    set_person_roles(db, actor(admin), person.id, [role(db, "elder").id])
    assert eligible(db, targets) == set()
    db.add(GroupMembership(group_id=team.id, person_id=person.id))
    db.commit()
    assert eligible(db, targets) == {account.id}
    set_person_roles(db, actor(admin), person.id, [])
    assert eligible(db, targets) == {account.id}
    assert not eligible(db, ["role:1"], assignment=True)
    with pytest.raises(ValidationError):
        Definition(name="Care", steps=[dict(name="Call", owner="role:1")])


def test_migration_uses_existing_people_never_guesses_from_names(ctx):
    from src.app.schema_updates import _group_responsibilities

    db, admin, person = ctx
    ministry = Department(name="Service", ministry_key=SERVICE_LEADING)
    db.add_all([ministry, Group(name="Elders")])
    db.flush()
    db.add(
        DepartmentPerson(
            department_id=ministry.id, person_id=person.id, notes="retain me"
        )
    )
    db.commit()
    assert not belongs(db, person.id, SERVICE_LEADING)
    for _ in range(2):
        _group_responsibilities(db.connection())
    assert belongs(db, person.id, SERVICE_LEADING)
    assert db.scalar(select(GroupMembership)).notes == "retain me"
    assert len(functions(db, person.id)) == 1
    assert not belongs(db, person.id, ELDERSHIP)


def test_coordinator_position_is_scoped_even_before_optional_roles(ctx):
    db, admin, person = ctx
    team = Group(
        name="Sunday", department=Department(name="A", ministry_key=SERVICE_LEADING)
    )
    other = Group(
        name="Welcome", department=Department(name="B", ministry_key="hospitality")
    )
    db.add_all([team, other])
    db.flush()
    appointment = RoleAssignment(
        person_id=person.id,
        scope_key="ministry",
        role=AppRole(
            kind="ministry_leader",
            department_id=team.department_id,
            name="Sunday coordinator",
        ),
    )
    db.add(appointment)
    db.commit()
    assert coordinator_groups(db, person.id) == {team.id}
    assert not belongs(db, person.id, SERVICE_LEADING)
    db.delete(appointment)
    db.commit()
    assert not coordinator_groups(db, person.id)


def test_final_plan_review_goes_to_appointed_coordinator_only(ctx):
    from types import SimpleNamespace
    from src.app.notifications.models import Notice
    from src.app.rosters.leading import notify

    db, admin, person = ctx
    ministry = Department(name="Sunday", ministry_key=SERVICE_LEADING)
    account = User(email="coordinator@example.org", person_id=person.id, enabled=True)
    db.add_all([ministry, account])
    db.flush()
    db.add(
        RoleAssignment(
            person_id=person.id,
            scope_key="ministry",
            role=AppRole(
                name="Appointment", kind="ministry_leader", department_id=ministry.id
            ),
        )
    )
    db.commit()
    notify(db, SimpleNamespace(id=7, department_id=ministry.id))
    db.flush()
    recipients = list(
        db.scalars(select(Notice.user_id).where(Notice.target_type == "leader_review"))
    )
    assert recipients == [account.id]
    assert admin.id not in recipients


def test_directory_filters_use_active_group_membership(ctx):
    from src.app.people.daos.peopleQuery import apply_people_filters
    from src.app.people.models.database.models import Person
    from src.app.people.models.search import PeopleSearchFilters
    from datetime import date

    db, admin, person = ctx
    group = Group(
        name="North", department=Department(name="Council", ministry_key=ELDERSHIP)
    )
    membership = GroupMembership(group=group, person_id=person.id)
    db.add(membership)
    db.commit()
    for filters in (
        PeopleSearchFilters(department_id=group.department_id),
        PeopleSearchFilters(group_id=group.id),
    ):
        membership.date_left = None
        db.flush()
        query = apply_people_filters(db.query(Person), filters)
        assert query.all() == [person]
        membership.date_left = date.today()
        db.flush()
        assert query.all() == []


def test_migration_does_not_widen_role_filters_or_keep_role_assignments(ctx):
    from src.app.schema_updates import _group_responsibilities
    from src.app.people_flows.models import Flow, Step, Run
    from src.app.domain_events.models import Rule, DomainEventType

    db, admin, person = ctx
    db.add(Flow(id=1, name="Care", description="", options={}, creator=admin.id))
    db.add(
        DomainEventType(
            key="people_flow.task_completed", label="Done", scope_kind="party"
        )
    )
    db.flush()
    db.add(
        Step(
            id=1,
            flow=1,
            position=1,
            name="Call",
            instructions="",
            actions=[],
            owner="role:3",
        )
    )
    db.flush()
    db.add(Run(id=1, flow=1, person=person.id, step=1, assignee="role:3"))
    db.add(
        Rule(
            id=1,
            event_type="people_flow.task_completed",
            scope_role_id=3,
            target_kind="person",
            target_id=str(admin.id),
            enabled=True,
        )
    )
    db.commit()
    for _ in range(2):
        _group_responsibilities(db.connection())
    db.expire_all()
    assert not db.get(Rule, 1).enabled
    assert db.get(Step, 1).owner is None
    assert db.get(Run, 1).assignee is None
    assert db.get(Run, 1).version == 2
