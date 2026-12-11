from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from src.app.access.models import PersonRole, Role
from src.app.access.service import bootstrap_superadmin
from src.app.events.models.events import PlanInput
from src.app.events.routers.event import get_plan, list_events, list_series, save_plan
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.sermons.models import Sermon
from src.app.sermons.router import get as read_sermon, get_private, list_sermons
from src.app.users.models.database.models import User
from fastapi import Response

from test_events_services import db, events, _sunday_service  # pytest fixtures


@pytest.fixture
def actor_factory(db):
    admin = User(email="plan-admin@example.test", password="not-used", enabled=True)
    db.add(admin)
    db.flush()
    bootstrap_superadmin(db, admin.id)

    def actor(role_key):
        person = Person(first_name=role_key)
        db.add(person)
        db.flush()
        user = User(email=f"{role_key}-{person.id}@example.test", enabled=True, person_id=person.id)
        db.add(user)
        role = db.scalar(select(Role).where(Role.key == role_key))
        if role:
            db.add(PersonRole(person_id=person.id, role_id=role.id))
        db.commit()
        return user
    return actor


def rejected(call, *args, **kwargs):
    with pytest.raises(HTTPException) as denied:
        call(*args, **kwargs)
    assert denied.value.status_code == 403


def test_service_leader_can_edit_and_finalise_without_being_assignable_to_event(db, events, actor_factory):
    series = _sunday_service(events, db)
    leader = actor_factory("service-leader")
    day = date(2026, 11, 1)
    view = get_plan(series.id, day, events, leader)
    assert not view.service_leader
    assert view.can_edit and view.can_edit_songs and view.can_finalise and not view.can_delete
    result = save_plan(series.id, day, PlanInput(status="final", items=[{"item_type": "reading", "title": "Romans"}]),
                       events, leader)
    assert result.status == "final" and result.items[0].title == "Romans"
    rejected(get_plan, series.id, day, events, actor_factory("no-role"))


def test_coordinator_can_edit_owned_song_but_not_other_rows_or_finalise(db, events, actor_factory):
    series = _sunday_service(events, db)
    coordinator = actor_factory("worship-coordinator")
    team = Group(name="Band A", status="active")
    other = Group(name="Band B", status="active")
    db.add_all([team, other])
    db.flush()
    db.add(GroupMembership(group_id=team.id, person_id=coordinator.person_id, status="active"))
    db.commit()

    day = date(2026, 11, 1)
    ordinary_rows = [
        {"item_type": "song", "title": "Old title"},
        {"item_type": "reading", "title": "Psalm 23"},
        {"item_type": "song", "title": "Other team's song", "assigned_group_id": other.id},
    ]
    events.save_plan(series.id, day, PlanInput(worship_team_group_id=team.id, service_theme="Grace", items=ordinary_rows))
    visible = get_plan(series.id, day, events, coordinator)
    assert visible.can_edit_songs and not visible.can_edit and not visible.can_finalise
    assert visible.editable_song_group_ids == [team.id]
    rejected(get_plan, series.id, date(2026, 11, 8), events, coordinator)

    edited = [dict(ordinary_rows[0], title="New title"), *ordinary_rows[1:]]
    view = save_plan(series.id, day, PlanInput(items=edited), events, coordinator)
    assert [item.title for item in view.items] == ["New title", "Psalm 23", "Other team's song"]
    for plan in [
        PlanInput(items=[edited[0], dict(edited[1], title="Changed"), edited[2]]),
        PlanInput(items=edited[:2]),
        PlanInput(items=[*edited[:2], dict(edited[2], assigned_group_id=team.id)]),
        PlanInput(items=edited, status="final"),
        PlanInput(items=edited, service_theme=None),
        PlanInput(items=edited, worship_team_group_id=other.id),
    ]:
        rejected(save_plan, series.id, day, plan, events, coordinator)
        db.rollback()
    assert events.get_plan(series.id, day).service_theme == "Grace"


def test_team_calendar_and_plan_follow_actual_assignments(db, events, actor_factory):
    series = _sunday_service(events, db)
    member = actor_factory("team-member")
    day = date(2026, 11, 1)
    next_day = date(2026, 11, 8)
    group = Group(name="Team A", status="active")
    db.add(group)
    db.flush()
    membership = GroupMembership(group_id=group.id, person_id=member.person_id, status="active")
    db.add(membership)
    db.commit()
    events.save_plan(series.id, day, PlanInput(worship_team_group_id=group.id, items=[{"item_type": "song", "title": "Amen"}]))
    events.save_plan(series.id, next_day, PlanInput(items=[{"item_type": "song", "title": "Unassigned"}]))
    view = get_plan(series.id, day, events, member)
    assert not view.can_edit and not view.can_edit_songs
    result = list_events(day, next_day, type_id=None, service=events, current_user=member)
    assert [item.original_date for item in result] == [day]
    assert [row.id for row in list_series(service=events, current_user=member)] == [series.id]
    rejected(save_plan, series.id, day, PlanInput(), events, member)
    db.rollback()
    membership.status = "inactive"
    db.commit()
    rejected(get_plan, series.id, day, events, member)


def test_preacher_sees_only_their_sermon_and_cannot_see_private_notes(db, events, actor_factory):
    preacher = actor_factory("preacher")
    own = Sermon(title="Mine", preacher_id=preacher.person_id, manuscript="Private")
    other = Sermon(title="Not mine", manuscript="Another manuscript")
    db.add_all([own, other])
    db.commit()
    listing = list_sermons(q="", page=1, db=db, actor=preacher)
    assert [row["title"] for row in listing["items"]] == ["Mine"]
    assert listing["total"] == 1
    assert not read_sermon(own.id, db, preacher)["can_view_private"]
    rejected(read_sermon, other.id, db, preacher)
    rejected(get_private, own.id, Response(), db, preacher)


def test_global_view_does_not_promote_an_assigned_only_edit_grant(db, events, actor_factory):
    from src.app.access.models import RoleGrant

    series = _sunday_service(events, db)
    actor = actor_factory("no-role")
    grants = Role(key="mixed-scope-test", name="Mixed test", name_key="mixed test", system=False,
                  grants=[RoleGrant(permission="services.view", scope="global"),
                          RoleGrant(permission="services.edit", scope="assigned")])
    db.add(grants)
    db.flush()
    db.add(PersonRole(person_id=actor.person_id, role_id=grants.id))
    db.commit()
    first, next_ = date(2026, 11, 1), date(2026, 11, 8)
    events.save_plan(series.id, first, PlanInput(items=[
        {"item_type": "reading", "title": "First reading", "person_id": actor.person_id}]))
    assert get_plan(series.id, first, events, actor).can_edit
    assert not get_plan(series.id, next_, events, actor).can_edit
    rejected(save_plan, series.id, next_, PlanInput(items=[{"item_type": "reading", "title": "Added"}]), events, actor)


def test_planner_reference_is_limited_to_editors_and_does_not_grant_directory(db, events, actor_factory):
    from src.app.access.service import scopes_for
    from src.app.events.models.database.models import NamedServiceTemplate
    from src.app.events.routers.planning_reference import planning_groups, planning_people, planning_templates, planning_template

    series = _sunday_service(events, db)
    leader = actor_factory("service-leader")
    reader = actor_factory("team-member")
    day = date(2026, 11, 1)
    person = Person(first_name="Maya", last_name="Naidoo", email="private@example.test",
                    mobile_number="+27000000000", pastoral_notes="Not for this tool")
    group = Group(name="Sunday readers", status="active", contact_email="private-group@example.test")
    template = NamedServiceTemplate(name="Communion", name_key="communion",
                                    items=[{"item_type": "reading", "title": "Scripture reading"}])
    db.add_all([person, group, template])
    db.commit()
    people = planning_people(series.id, day, Response(), "Maya Nai", leader, events)
    assert people == {"items": [{"id": person.id, "first_name": "Maya", "last_name": "Naidoo", "preferred_name": None}]}
    items = planning_groups(series.id, day, Response(), leader, events)["items"]
    assert {"id": group.id, "name": "Sunday readers"} in items
    assert all(set(option) == {"id", "name"} for option in items)
    assert planning_templates(series.id, day, Response(), leader, events)[0].id == template.id
    assert planning_template(series.id, day, template.id, Response(), leader, events).items[0].title == "Scripture reading"
    assert "global" in scopes_for(db, leader.person_id, "songs.view")
    for permission in ("people.view", "people.lookup", "groups.view", "groups.lookup", "songs.create", "songs.edit", "songs.delete",
                       "song_sheets.view", "song_usage.view", "events.view", "service_templates.view"):
        assert not scopes_for(db, leader.person_id, permission)
    events.save_plan(series.id, day, PlanInput(items=[{"item_type": "reading", "person_id": reader.person_id}]))
    assert get_plan(series.id, day, events, reader).can_edit is False
    rejected(planning_people, series.id, day, Response(), "Maya", reader, events)
