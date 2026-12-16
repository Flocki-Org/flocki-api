from datetime import date

import pytest
from fastapi import FastAPI

from src.app.departments.models.database.models import Department, DepartmentGroup
from src.app.events.models.events import PlanInput, TemplateInput, UpdateOccurrence
from src.app.events.routers import event
from src.app.events.services.eventService import EventService, InvalidEventException
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment
from src.app.rosters.service import auto_accept
from test_events_services import _sunday_service, db, events, worship_groups  # pytest fixtures
from test_planning_songs import ASGITest
from test_rbac_planning import actor_factory  # pytest fixture

DAY = date(2026, 11, 1)
NEXT = date(2026, 11, 8)
SONG = {"item_type": "song", "title": "Doxology"}


def duty(db, series, ministry_id, *, target=DAY, group=None, person=None, state="published"):
    slot = DutyAssignment(department_id=ministry_id, service_series_id=series.id, service_original_date=target,
                          label="Lead worship", group_id=group.id if group else None,
                          person_id=person.id if person else None)
    if state == "published":
        auto_accept(slot)
    else:
        slot.state = state
    db.add(slot)
    db.flush()
    return slot


def test_roster_follows_exact_moved_occurrence_and_defaults_only_unassigned_song_rows(db, events):
    team, other = worship_groups(db, "Morning band", "Alternate band")
    ministry = db.get(Department, team.department_id)
    ministry.roster_enabled = True
    series = _sunday_service(events, db)
    another_series = _sunday_service(events, db, title="Evening service")
    duty(db, series, ministry.id, group=team)
    duty(db, another_series, ministry.id, group=other)
    events.replace_template(series.id, TemplateInput(items=[
        SONG, {**SONG, "assigned_group_id": other.id}, {**SONG, "skip_worship_team_default": True},
        {"item_type": "reading", "title": "Psalm 23"},
    ]))
    moved_day = date(2026, 11, 2)
    events.update_occurrence(series.id, DAY, UpdateOccurrence(date=moved_day))

    plan = events.get_plan(series.id, DAY)
    assert plan.occurrence.date == moved_day
    assert plan.rostered_worship_team.id == team.id and plan.worship_team_group_id is None
    assert plan.effective_worship_team_group_id == team.id
    assert [i.effective_group_id for i in plan.items] == [team.id, other.id, None, None]
    assert events.get_plan(another_series.id, DAY).rostered_worship_team.id == other.id
    assert events.get_plan(series.id, NEXT).rostered_worship_team is None
    events.cancel_occurrence(series.id, DAY)
    assert events.get_plan(series.id, DAY).rostered_worship_team is None


def test_eligible_roster_team_requires_active_membership_and_one_distinct_accepted_group(db, events):
    team, other = worship_groups(db, "Band A", "Band B")
    ministry = db.get(Department, team.department_id)
    ministry.roster_enabled = True
    series = _sunday_service(events, db)
    outsider = Group(name="Outside")
    archived = Group(name="Archived team", department_id=ministry.id, status="archived")
    unrelated = Department(name="Not Worship", ministry_key="hospitality", roster_enabled=True)
    performer = Person(first_name="Soloist")
    db.add_all([outsider, archived, unrelated, performer])
    db.flush()
    duty(db, series, ministry.id, group=team)
    duty(db, series, ministry.id, group=team)  # two roles, one team
    duty(db, series, ministry.id, group=other, state="draft")
    duty(db, series, ministry.id, group=other, state="cancelled")
    declined = duty(db, series, ministry.id, group=other)
    declined.response = "declined"
    duty(db, series, ministry.id, group=outsider)
    duty(db, series, ministry.id, group=archived)
    duty(db, series, unrelated.id, group=other)
    duty(db, series, ministry.id, person=performer)
    db.commit()
    assert events.get_plan(series.id, DAY).rostered_worship_team.id == team.id
    extra = duty(db, series, ministry.id, group=other)
    db.commit()
    assert events.get_plan(series.id, DAY).rostered_worship_team is None
    extra.state = "cancelled"
    ministry.roster_enabled = False
    db.commit()
    plan = events.get_plan(series.id, DAY)
    assert plan.rostered_worship_team is None
    assert [g.id for g in plan.worship_team_options] == [team.id, other.id]
    ministry.active = False
    db.commit()
    assert events.get_plan(series.id, DAY).worship_team_options == []


def test_manual_override_leaves_roster_untouched_and_finalisation_freezes_inherited_team(db, events):
    team, other = worship_groups(db, "Band A", "Band B")
    db.get(Department, team.department_id).roster_enabled = True
    series = _sunday_service(events, db)
    slot = duty(db, series, team.department_id, group=team)
    db.commit()
    response = {"status": "confirmed", "assignee": {"group_id": team.id}}
    rows = [{**SONG, "assignment_response": response}]
    plan = events.save_plan(series.id, DAY, PlanInput(items=rows))
    assert plan.items[0].assignment_response.status == "confirmed"
    assert plan.worship_team_group_id is None and plan.effective_worship_team_group_id == team.id
    plan = events.save_plan(series.id, DAY, PlanInput(worship_team_group_id=other.id, items=rows))
    assert plan.worship_team_group_id == other.id
    assert plan.rostered_worship_team.id == team.id
    assert plan.items[0].effective_group_id == other.id and plan.items[0].assignment_response is None
    plan = events.save_plan(series.id, DAY, PlanInput(status="final", worship_team_group_id=None, items=rows))
    assert plan.worship_team_group_id == team.id
    assert plan.items[0].assignment_response.status == "confirmed"
    assert slot.group_id == team.id and slot.revision == 1
    slot.group_id = other.id
    db.commit()
    plan = events.get_plan(series.id, DAY)
    assert plan.effective_worship_team_group_id == team.id and plan.rostered_worship_team.id == other.id
    assert plan.items[0].effective_group_id == team.id
    # Explicitly following the roster again will snapshot the replacement, not edit the duty.
    plan = events.save_plan(series.id, DAY, PlanInput(status="final", worship_team_group_id=None, items=rows))
    assert plan.worship_team_group_id == other.id and slot.group_id == other.id
    assert plan.items[0].assignment_response is None


def test_existing_final_without_team_stays_unassigned_if_roster_is_added_later(db, events):
    [team] = worship_groups(db, "Band A")
    db.get(Department, team.department_id).roster_enabled = True
    series = _sunday_service(events, db)
    events.save_plan(series.id, DAY, PlanInput(status="final", items=[SONG]))
    duty(db, series, team.department_id, group=team)
    db.commit()
    result = events.get_plan(series.id, DAY)
    assert result.rostered_worship_team.id == team.id
    assert result.effective_worship_team_group_id is None
    unchanged = events.save_plan(series.id, DAY, PlanInput(status="final", worship_team_group_id=None, items=[SONG]))
    assert unchanged.effective_worship_team_group_id is None
    explicit = events.save_plan(series.id, DAY, PlanInput(status="final", worship_team_group_id=team.id, items=[SONG]))
    assert explicit.effective_worship_team_group_id == team.id


def test_reject_outside_or_archived_groups_but_preserve_legacy_selection_until_replaced(db, events):
    [team] = worship_groups(db, "Band A")
    linked = Group(name="Band B")
    outside = Group(name="Outside")
    archived = Group(name="Archived", department_id=team.department_id, status="archived")
    db.add_all([linked, outside, archived])
    db.flush()
    db.add(DepartmentGroup(department_id=team.department_id, group_id=linked.id))
    db.commit()
    series = _sunday_service(events, db)
    events.save_plan(series.id, DAY, PlanInput(items=[SONG]))
    occurrence = events.dao.get_occurrence(series.id, DAY)
    occurrence.worship_team_group_id = outside.id  # persisted by the previous validation rule
    db.commit()
    result = events.save_plan(series.id, DAY, PlanInput(worship_team_group_id=outside.id, items=[SONG]))
    assert result.worship_team_group_id == outside.id
    assert [g.id for g in result.worship_team_options] == [team.id, linked.id]
    assert events.save_plan(series.id, DAY, PlanInput(worship_team_group_id=None, items=[SONG])).worship_team_group_id is None
    assert events.save_plan(series.id, DAY, PlanInput(worship_team_group_id=linked.id, items=[SONG])).worship_team_group_id == linked.id
    for invalid in [outside.id, archived.id, 9999]:
        with pytest.raises(InvalidEventException, match="active group from the Worship ministry"):
            events.save_plan(series.id, DAY, PlanInput(worship_team_group_id=invalid, items=[SONG]))
        db.rollback()
    assert events.get_plan(series.id, DAY).worship_team_group_id == linked.id


def test_plan_endpoint_scopes_options_to_editors_without_granting_roster_based_draft_access(db, events, actor_factory):
    team, other = worship_groups(db, "Band A", "Band B")
    db.get(Department, team.department_id).roster_enabled = True
    series = _sunday_service(events, db)
    duty(db, series, team.department_id, group=team)
    db.commit()
    events.save_plan(series.id, DAY, PlanInput(items=[SONG]))
    editor = actor_factory("service-leader")
    member = actor_factory("team-member")
    db.add(GroupMembership(group_id=team.id, person_id=member.person_id, status="active"))
    db.commit()
    endpoint = f"/events/occurrences/{series.id}/{DAY}/plan"

    def as_actor(actor):
        app = FastAPI()
        app.include_router(event.router)
        app.dependency_overrides[EventService] = lambda: events
        app.dependency_overrides[event.get_sermon_actor] = lambda: actor
        return ASGITest(app)

    client = as_actor(editor)
    result = client.get(endpoint)
    assert result.status_code == 200, result.text
    assert result.json()["worship_team_options"] == [{"id": team.id, "name": "Band A"}, {"id": other.id, "name": "Band B"}]
    assert result.json()["effective_worship_team_group_id"] == team.id
    reader_client = as_actor(member)
    assert reader_client.get(endpoint).status_code == 403
    final = client.request("PUT", endpoint, json={"status": "final", "items": [SONG]})
    assert final.status_code == 200 and final.json()["worship_team_group_id"] == team.id
    readonly = reader_client.get(endpoint)
    assert readonly.status_code == 200, readonly.text
    assert readonly.json()["worship_team_options"] == []
    assert readonly.json()["effective_worship_team_group_id"] == team.id
    assert reader_client.request("PUT", endpoint, json={"worship_team_group_id": other.id, "items": [SONG]}).status_code == 403


def test_event_detail_returns_roster_count_to_a_visible_actor(db, events, actor_factory):
    [team] = worship_groups(db, "Morning band")
    db.get(Department, team.department_id).roster_enabled = True
    series = _sunday_service(events, db)
    duty(db, series, team.department_id, group=team)
    duty(db, series, team.department_id, group=team, state="draft")
    db.commit()
    app = FastAPI()
    app.include_router(event.router)
    app.dependency_overrides[EventService] = lambda: events
    leader = actor_factory("service-leader")
    app.dependency_overrides[event.get_sermon_actor] = lambda: leader
    client = ASGITest(app)
    path = f"/events/occurrences/{series.id}/{DAY}"

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["title"] == "Morning Service"
    assert payload["roster_duty_count"] == 1

    outsider = actor_factory("no-role")
    app.dependency_overrides[event.get_sermon_actor] = lambda: outsider
    assert client.get(path).status_code == 403
