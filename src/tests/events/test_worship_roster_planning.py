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


def test_position_replacement_keeps_other_replies_and_serving_team(db, events):
    from src.app.rosters import lineups
    team, other = worship_groups(db, "Morning band", "Alternate band")
    mid = team.department_id
    db.get(Department, mid).roster_enabled = True
    series = _sunday_service(events, db)
    people = [Person(first_name=name) for name in ('Sarah', 'Peter', 'James')]
    db.add_all(people)
    db.flush()
    for p, g in zip(people, [team, team, other]):
        db.add(GroupMembership(person_id=p.id, group_id=g.id, status='active'))
    db.flush()
    a, b, c = [p.id for p in people]
    lineups.configure(db, mid, lineups.Settings(positions=[
        dict(name='Piano', people=[a, c]), dict(name='Guitar', people=[b])]))

    def save(pid, revision, responses):
        return lineups.apply(db, mid, series.id, DAY, lineups.Change(
            team=team.id, revision=revision, responses=responses, publish=True,
            seats=[dict(position='Piano', person_id=pid), dict(position='Guitar', person_id=b)]))

    data = save(a, 0, {})
    piano, guitar = [s['assignment'] for s in data['live']]
    db.get(DutyAssignment, piano).replies[0].response = 'declined'
    db.get(DutyAssignment, guitar).replies[0].response = 'accepted'
    db.commit()
    updated = save(c, 1, {piano: 'declined', guitar: 'accepted'})
    assert updated['live'][1]['assignment'] == guitar
    assert updated['live'][1]['response'] == 'accepted'
    assert db.get(DutyAssignment, piano).state == 'cancelled'
    assert db.get(DutyAssignment, updated['live'][0]['assignment']).replies[0].person_id == c
    assert events.get_plan(series.id, DAY).rostered_worship_team.id == team.id


def test_lineup_drafts_conflicts_and_cancellation(db, events):
    from datetime import datetime
    from fastapi import HTTPException
    from src.app.rosters import lineups, replies
    from src.app.rosters.models import RosterAbsence
    team, other = worship_groups(db, "Morning", "Evening")
    mid = team.department_id
    db.get(Department, mid).roster_enabled = True
    series = _sunday_service(events, db)
    member = Person(first_name="James")
    db.add(member)
    db.flush()
    db.add(GroupMembership(person_id=member.id, group_id=other.id, status="active"))
    db.flush()
    config = lineups.Settings(positions=[dict(name="Piano", people=[member.id])])
    lineups.configure(db, mid, config)
    change = lineups.Change(team=team.id, revision=0, seats=[dict(position="Piano", person_id=member.id)])
    with pytest.raises(HTTPException):
        lineups.check(db, mid, change, config, usual=True)
    initial = lineups.apply(db, mid, series.id, DAY, change)
    assert initial['draft'] and not initial['live']
    with pytest.raises(HTTPException):
        lineups.apply(db, mid, series.id, DAY, change)
    change.revision = initial["revision"]
    change.publish = True
    published = lineups.apply(db, mid, series.id, DAY, change)
    position = db.get(DutyAssignment, published["live"][0]["assignment"])
    assert replies.summary(db, position, DAY, None)["team"] == team.name
    event = events.get_occurrence(series.id, DAY)
    assert lineups.conflicts(events, event, mid) == {"busy": [], "absent": []}
    db.add(RosterAbsence(person_id=member.id, start=datetime(2026, 11, 1, 9), finish=datetime(2026, 11, 1, 10)))
    db.flush()
    assert lineups.conflicts(events, event, mid)["absent"] == [member.id]
    events.cancel_occurrence(series.id, DAY)
    assert position.state == 'cancelled'
    assert position.replies[0].delivery == 'obsolete'


def test_two_lineups_allow_dual_positions_with_independent_invitations(db, events):
    from fastapi import HTTPException
    from src.app.rosters import lineups
    a, b = worship_groups(db, "Opening", "Closing")
    mid = a.department_id
    db.get(Department, mid).roster_enabled = True
    series = _sunday_service(events, db)
    one, two = Person(first_name="Eden"), Person(first_name="Joel")
    db.add_all([one, two])
    db.flush()
    for person, team in [(one, a), (two, b)]:
        db.add(GroupMembership(group_id=team.id, person_id=person.id, status="active"))
    db.flush()
    lineups.configure(db, mid, lineups.Settings(positions=[
        dict(name='Piano', people=[one.id, two.id]), dict(name='Vocals', people=[one.id])]))
    change = lineups.Change(team=a.id, revision=0, publish=True,
                            seats=[dict(position=name, person_id=one.id) for name in ('Piano', 'Vocals')])
    first = lineups.apply(db, mid, series.id, DAY, change)
    second = lineups.apply(db, mid, series.id, DAY, lineups.Change(
        team=b.id, slot=2, revision=0, publish=True, seats=[dict(position='Piano', person_id=two.id)]))
    assert first["live"][0]["assignment"] != first["live"][1]["assignment"]
    for data, team in [(first, a), (second, b)]:
        row = db.get(DutyAssignment, data["live"][0]["assignment"])
        assert row.state == 'published'
        assert lineups.serving_team(db, row) == team.id
    assert events.get_plan(series.id, DAY).rostered_worship_team is None


@pytest.fixture
def line_up(db,events):
    from src.app.rosters import lineups
    a,b = worship_groups(db,'First','Second')
    mid = a.department_id
    db.get(Department,mid).roster_enabled = True
    person = Person(first_name='Pianist')
    db.add(person)
    db.flush()
    membership = GroupMembership(group_id=a.id,person_id=person.id,status='active')
    db.add(membership)
    db.flush()
    seats = [dict(position='Piano',person_id=person.id)]
    lineups.configure(db,mid,lineups.Settings(positions=[dict(name='Piano',people=[person.id])],
                            templates=[dict(team=a.id,seats=seats)]))
    return mid,a,b,membership,lineups.Change(team=a.id,seats=seats,revision=0,publish=True)


@pytest.mark.parametrize('single,scope', [(True,'this'),(False,'all'),(False,'this'),(False,'following')])
def test_moved_lineup_requires_new_reply(line_up,db,events,single,scope):
    from datetime import time
    from src.app.rosters import lineups
    mid,a,b,member,change = line_up
    s = _sunday_service(events,db,**({'recurrence':None} if single else {}))
    day = NEXT if scope=='following' else DAY
    data = lineups.apply(db,mid,s.id,day,change)
    duty = db.get(DutyAssignment,data['live'][0]['assignment'])
    duty.replies[0].response='accepted'
    db.commit()
    events.update_occurrence(s.id,day,UpdateOccurrence(scope=scope,start_time=time(8)))
    assert duty.replies[0].response is None
    assert duty.replies[0].delivery == 'pending'


def test_member_departure_reopens_seat_and_unblocks_settings(line_up,db,events):
    from src.app.rosters import lineups
    mid,a,b,member,change = line_up
    s = _sunday_service(events,db)
    data = lineups.apply(db,mid,s.id,DAY,change)
    db.get(DutyAssignment,data['live'][0]['assignment']).replies[0].response='accepted'
    member.status='inactive'
    db.commit()
    sheet = lineups.describe(db,db.get(DutyAssignment,data['id']))
    assert sheet['live'][0]['response']=='withdrawn'
    assert sheet['seats'][0]['person_id'] is None
    config = lineups.configure(db,mid,lineups.settings(db,mid))
    assert config.templates[0].seats[0].person_id is None


def test_draft_switch_and_discard(line_up,db,events,monkeypatch):
    from src.app.rosters import lineups, router
    from fastapi import HTTPException
    mid,a,b,member,change = line_up
    monkeypatch.setattr(router,'require_roster',lambda *args,**kw:(db.get(Department,mid),True))
    s = _sunday_service(events,db)
    other = _sunday_service(events,db,title='Concurrent')
    change.publish=False
    data=lineups.apply(db,mid,s.id,DAY,change)
    assert member.person_id in lineups.conflicts(events,events.get_occurrence(other.id,DAY),mid)['busy']
    change.team=b.id
    change.revision=1
    lineups.apply(db,mid,s.id,DAY,change)
    with pytest.raises(HTTPException):
        lineups.apply(db,mid,s.id,DAY,change.model_copy(update={'slot':2,'revision':0}))
    router.undo_lineup(mid,data['id'],router.Undo(action='discard',revision=2),None,events)
    assert db.get(DutyAssignment,data['id']).state=='cancelled'


def test_publish_empty_position_then_remove_team(line_up,db,events,monkeypatch):
    from src.app.rosters import lineups,router
    mid,a,b,member,change=line_up
    monkeypatch.setattr(router,'require_roster',lambda *args,**kw:(db.get(Department,mid),True))
    s=_sunday_service(events,db)
    data=lineups.apply(db,mid,s.id,DAY,change)
    duty_id=data['live'][0]['assignment']
    change.revision=1
    change.responses={duty_id:None}
    change.seats[0].person_id=None
    lineups.apply(db,mid,s.id,DAY,change)
    assert db.get(DutyAssignment,duty_id).state=='cancelled'
    router.undo_lineup(mid,data['id'],router.Undo(action='remove',revision=2),None,events)
    assert db.get(DutyAssignment,data['id']).state=='cancelled'


def test_upgrade_preserves_previous_roster(line_up, db, events):
    import json
    from src.app.rosters import records, models, lineups
    mid, a, _, member, change = line_up
    series = _sunday_service(events, db)
    data = lineups.apply(db, mid, series.id, DAY, change)
    settings = lineups.settings(db, mid)
    old = records.read(db, data["id"], "published")
    records.save(db, data["id"], "published")
    db.get(models.TeamLineup, data["id"]).published = json.dumps(old)
    db.get(models.RosterPreferences, mid).settings = settings.model_dump_json()
    db.flush()
    records.upgrade(db.connection())
    db.expire_all()
    assert lineups.settings(db, mid) == settings
    assert records.read(db, data["id"], "published") == old
    assert db.get(models.TeamLineup, data["id"]).published is None


def test_published_positions_supply_coverage_without_configuration(line_up, db, events, monkeypatch):
    from types import SimpleNamespace
    from src.app.rosters import lineups, router
    mid, a, _, member, change = line_up
    series = _sunday_service(events, db)
    data = lineups.apply(db, mid, series.id, DAY, change)
    db.get(DutyAssignment, data["live"][0]["assignment"]).replies[0].response = "accepted"
    monkeypatch.setattr(router, "require_roster", lambda *args, **kw: (db.get(Department, mid), True))
    monkeypatch.setattr(router, "accessible_rosters", lambda *args: [{"id":mid, "name":"Worship"}])
    actor = SimpleNamespace(user_id=1)

    assert router.staffing(series.id, DAY, actor, events)[0]["state"] == "confirmed"

    from datetime import datetime, time
    from src.app.rosters.models import RosterAbsence
    away = RosterAbsence(person_id=member.person_id, start=datetime.combine(DAY, time.min),
                         finish=datetime.combine(DAY, time.max))
    db.add(away)
    db.commit()
    def coverage():
        return {d["label"]: d for d in router.staffing(series.id, DAY, actor, events)[0]["duties"]}
    affected = coverage()
    for label in ("Piano",):
        assert affected[label]["needs_cover"] and affected[label]["confirmed"] == 0
        assert affected[label]["assigned"] == 1
    db.delete(away)
    db.commit()
    assert coverage()["Piano"]["confirmed"] == 1


def test_invalid_batch_rolls_back_earlier_dates(line_up, db, events, monkeypatch):
    from src.app.rosters import router
    from fastapi import HTTPException
    mid, a, _, member, change = line_up
    series = _sunday_service(events, db)
    monkeypatch.setattr(router, "require_roster", lambda *args, **kw: (db.get(Department, mid), True))
    change.publish = False
    requests = [router.DatedChange(series=series.id, day=d, **change.model_dump()) for d in (DAY, NEXT)]
    requests[1].revision = 9
    db.commit()
    with pytest.raises(HTTPException, match="No changes saved"):
        router.batch_lineups(mid, requests, None, events)
    assert not db.query(DutyAssignment).filter_by(department_id=mid).count()


def test_plain_duty_respects_time_away(line_up, db, events):
    from datetime import datetime, time
    from fastapi import HTTPException
    from src.app.rosters import models, replies
    mid, a, _, member, change = line_up
    series = _sunday_service(events, db)
    row = duty(db, series, mid, group=a, state="draft")
    db.add(models.RosterAbsence(person_id=member.person_id, start=datetime.combine(DAY,time.min),
                                finish=datetime.combine(NEXT,time.min)))
    db.flush()
    from src.app.rosters import router
    from unittest.mock import patch
    batch = router.Batch(slots=[dict(id=row.id, revision=row.revision)])
    with patch.object(router, "require_roster", return_value=(db.get(Department, mid), True)):
        assert router.review_assignments(mid, batch, None, events)[0]["absent"] == [member.person_id]
        router.publish(mid, batch, None, events)
    assert row.state == "published"


def test_position_invitation_honours_serving_team_mute(line_up, db, events, monkeypatch):
    from datetime import datetime
    from src.app.notifications.models import Subscription
    from src.app.rosters import delivery, lineups, replies
    from src.app.users.models.database.models import User
    mid, a, b, member, change = line_up
    monkeypatch.setattr(replies, "local_now", lambda: datetime(2026, 10, 30))
    series = _sunday_service(events, db)
    user = User(person_id=member.person_id, email="piano@example.org", enabled=True)
    db.add(user)
    db.flush()
    db.add(Subscription(user_id=user.id, section="email"))
    change.team = b.id
    data = lineups.apply(db, mid, series.id, DAY, change)
    job = db.get(DutyAssignment, data["live"][0]["assignment"]).replies[0]
    assert delivery.prepare(db, job)[2] == user.email
    db.add(Subscription(user_id=user.id, section=f"mute:group:{b.id}"))
    db.flush()
    assert delivery.prepare(db, job)[2] is None


def test_declined_position_alerts_coordinator(line_up, db, events):
    from src.app.departments.models.database.models import AppRole, RoleAssignment
    from src.app.notifications.models import Notice
    from src.app.rosters import lineups, replies
    from src.app.users.models.database.models import User
    mid, a, b, member, change = line_up
    series = _sunday_service(events, db)
    coordinator = Person(first_name="Coordinator")
    role = AppRole(name="Music coordinator", kind="ministry_leader", department_id=mid)
    db.add_all([coordinator, role])
    db.flush()
    user = User(person_id=coordinator.id, email="coordinator@example.org", enabled=True)
    db.add_all([user, RoleAssignment(person_id=coordinator.id, role_id=role.id, scope_key="ministry")])
    data = lineups.apply(db, mid, series.id, DAY, change)
    row = db.get(DutyAssignment, data["live"][0]["assignment"])
    replies.record(db, row, member.person_id, "declined")
    from src.app.notifications.router import inbox
    from src.app.notifications.models import now
    note = db.query(Notice).filter_by(user_id=user.id, kind="roster_decline", target_id=row.id).one()
    assert inbox(before=None, limit=20, actor=user, service=events)["items"]
    note.read_at = now()
    db.commit()
    replies.record(db, row, member.person_id, "accepted")
    replies.record(db, row, member.person_id, "declined")
    assert note.read_at is None


def test_non_rosterable_group_keeps_membership_and_published_assignment(db, events):
    from fastapi import HTTPException
    from src.app.rosters import lineups, router
    from src.app.rosters.service import ministry_groups, rosterable_groups

    team, container = worship_groups(db, "Team A", "Full Worship")
    mid = team.department_id
    ministry = db.get(Department, mid)
    ministry.roster_enabled = True
    series = _sunday_service(events, db)
    member = Person(first_name="Sam")
    db.add(member)
    db.flush()
    db.add_all([GroupMembership(group_id=g.id, person_id=member.id, status="active")
                for g in (team, container)])
    db.flush()
    config = lineups.configure(db, mid, lineups.Settings(
        positions=[dict(name="Piano", people=[member.id])],
        templates=[dict(team=container.id, seats=[dict(position="Piano", person_id=member.id)])],
    ))
    published = lineups.apply(db, mid, series.id, DAY, lineups.Change(
        team=container.id, seats=config.templates[0].seats, revision=0, publish=True))
    container.rosterable = False
    db.commit()

    assert set(db.scalars(ministry_groups(mid))) == {team.id, container.id}
    assert list(db.scalars(rosterable_groups(mid))) == [team.id]
    assert lineups.settings(db, mid).templates[0].team == container.id
    with pytest.raises(HTTPException, match="enabled for rostering"):
        lineups.apply(db, mid, series.id, NEXT, lineups.Change(
            team=container.id, seats=config.templates[0].seats, revision=0))
    with pytest.raises(HTTPException, match="enabled for rostering"):
        router.valid_choice(events, ministry, router.DutyInput(
            label="Worship Team", group_id=container.id,
            service_series_id=series.id, service_original_date=NEXT))
    assert db.get(DutyAssignment, published["id"]).state == "published"
    assert events.get_plan(series.id, DAY).rostered_worship_team.id == container.id
    container.rosterable = True
    db.commit()
    assert container.id in db.scalars(rosterable_groups(mid))


def test_disabled_team_not_selectable_on_plan(line_up, db, events):
    mid, team, container, _, change = line_up
    series = _sunday_service(events, db)
    container.rosterable = False
    db.commit()
    assert [g.id for g in events.get_plan(series.id, DAY).worship_team_options] == [team.id]
    with pytest.raises(InvalidEventException):
        events.save_plan(series.id, DAY, PlanInput(worship_team_group_id=container.id, items=[SONG]))
    with pytest.raises(InvalidEventException):
        events.save_plan(series.id, DAY, PlanInput(items=[dict(SONG, assigned_group_id=container.id)]))


def test_rejoining_does_not_restore_confirmation(line_up, db, events, monkeypatch):
    from datetime import datetime
    from src.app.rosters import lineups, replies
    monkeypatch.setattr(replies, "local_now", lambda: datetime(2026, 10, 30))
    mid, team, _, member, change = line_up
    series = _sunday_service(events, db)
    data = lineups.apply(db, mid, series.id, DAY, change)
    slot = db.get(DutyAssignment, data["live"][0]["assignment"])
    replies.record(db, slot, member.person_id, "accepted")
    member.status = "inactive"
    db.commit()
    member.status = "active"
    db.commit()
    info = lineups.describe(db, db.get(DutyAssignment, data["id"]))
    assert info["live"][0]["response"] == "withdrawn"
    assert info["seats"][0]["person_id"] is None
    change.revision, change.responses = info["revision"], {slot.id: "withdrawn"}
    updated = lineups.apply(db, mid, series.id, DAY, change)
    assert updated["live"][0]["assignment"] != slot.id
    assert updated["live"][0]["response"] is None


@pytest.mark.parametrize("cancel", [True, False])
def test_reinstating_event_requires_review(line_up, db, events, cancel):
    from src.app.rosters import lineups, replies
    from src.app.events.models.events import RecurrenceInput
    mid, team, _, member, change = line_up
    series = _sunday_service(events, db)
    data = lineups.apply(db, mid, series.id, NEXT, change)
    slot = db.get(DutyAssignment, data["live"][0]["assignment"])
    replies.record(db, slot, member.person_id, "accepted")
    single = duty(db, series, mid, target=NEXT, person=db.get(Person, member.person_id), state="draft")
    replies.publish_duty(db, single)
    replies.record(db, single, member.person_id, "accepted")
    if cancel:
        events.cancel_occurrence(series.id, NEXT)
        events.restore_occurrence(series.id, NEXT)
    else:
        for step in (2, 1):
            rule = RecurrenceInput(frequency="weekly", interval=step, weekdays=["SU"])
            events.update_occurrence(series.id, DAY, UpdateOccurrence(scope="all", recurrence=rule))
    assert slot.state == "cancelled"
    assert single.state == "draft" and not single.replies
    parent = db.get(DutyAssignment, data["id"])
    sheet = lineups.describe(db, parent)
    assert parent.state == "draft" and sheet["draft"] and not sheet["live"]
    assert sheet["seats"][0]["person_id"] == member.person_id


def test_team_conflicts_and_live_membership_counts(line_up, db, events):
    from src.app.rosters import lineups, replies
    mid, team, _, member, change = line_up
    series = _sunday_service(events, db)
    row = duty(db, series, mid, group=team, state="draft")
    replies.publish_duty(db, row)
    replies.record(db, row, member.person_id, "accepted")
    assert replies.group_status(db, row, set()) == (True, False)
    assert replies.group_status(db, row, {member.person_id}) == (False, True)
    other = _sunday_service(events, db, title="Concurrent event")
    assert member.person_id in lineups.conflicts(events, events.get_occurrence(other.id, DAY), mid)["busy"]
    person = Person(first_name="New")
    db.add(person)
    db.flush()
    db.add(GroupMembership(group_id=team.id, person_id=person.id, status="active"))
    db.commit()
    assert replies.group_status(db, row, set()) == (False, False)


def test_time_away_after_invitation_and_targeted_retry(line_up, db, events, monkeypatch):
    from datetime import datetime, time
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.app.rosters import delivery, lineups, replies, router
    monkeypatch.setattr(replies, "local_now", lambda: datetime(2026, 10, 30))
    mid, a, b, member, change = line_up
    monkeypatch.setattr(router, "require_roster", lambda *args, **kw: (db.get(Department, mid), True))
    series = _sunday_service(events, db)
    data = lineups.apply(db, mid, series.id, DAY, change)
    slot = db.get(DutyAssignment, data["live"][0]["assignment"])
    actor = SimpleNamespace(person_id=member.person_id)
    away = router.add_absence(router.AbsenceInput(start=datetime.combine(DAY, time.min),
                             finish=datetime.combine(DAY, time.max)), actor, events)
    assert away["conflicts"][0]["id"] == slot.id
    assert replies.my_assignments(events, actor, 0)["assignments"][0]["unavailable"]
    assert delivery.prepare(db, slot.replies[0]) is None
    with pytest.raises(HTTPException):
        replies.record(db, slot, member.person_id, "accepted")
    slot.replies[0].delivery = "failed"
    db.commit()
    with pytest.raises(HTTPException):
        router.remind(mid, slot.id, member.person_id, actor, events)
    router.remove_absence(away["id"], actor, events)
    assert router.remind(mid, slot.id, member.person_id, actor, events)["queued"]
    with pytest.raises(HTTPException):
        router.remind(mid, slot.id, member.person_id, actor, events)
    replies.record(db, slot, member.person_id, "accepted")
    with pytest.raises(HTTPException):
        router.remind(mid, slot.id, member.person_id, actor, events)


def test_bulk_review_allows_multiple_duties_without_acknowledgement(line_up, db, events, monkeypatch):
    from src.app.rosters import lineups, router
    from fastapi import HTTPException
    mid, team, _, member, change = line_up
    monkeypatch.setattr(router, "require_roster", lambda *args, **kw: (db.get(Department, mid), True))
    series = _sunday_service(events, db)
    change.publish = False
    config = lineups.settings(db, mid)
    config.positions.append(lineups.Capability(name="Vocals", people=[member.person_id]))
    lineups.configure(db, mid, config)
    change.seats.append(lineups.Seat(position="Vocals", person_id=member.person_id))
    result = lineups.apply(db, mid, series.id, DAY, change)
    assert router.review_lineups(mid, [result["id"]], None, events) == [
        dict(id=result["id"], busy=[], absent=[])]
    update = router.DatedChange(series=series.id, day=DAY, **change.model_dump())
    update.publish, update.revision = True, result["revision"]
    assert len(router.batch_lineups(mid, [update], None, events)[0]["live"]) == 2

def test_schedule_switches_save_together_and_protect_other_ministries(line_up, db, events):
    from src.app.rosters import lineups
    from fastapi import HTTPException
    mid, team, other, _, change = line_up
    series = _sunday_service(events, db)
    live = lineups.apply(db, mid, series.id, DAY, change)
    settings = lineups.settings(db, mid)
    assert "requirements" not in settings.model_dump()
    settings.team_changes = [lineups.TeamChange(id=team.id, rosterable=False)]
    lineups.configure(db, mid, settings)
    assert not team.rosterable and other.rosterable
    assert db.get(DutyAssignment, live["id"]).state == "published"
    assert lineups.settings(db, mid).templates[0].team == team.id
    with pytest.raises(HTTPException, match="enabled"):
        lineups.apply(db, mid, series.id, NEXT, change)
    automatic = db.query(Group).filter_by(department_id=mid, automatic=True).one()
    foreign = Group(name="Elsewhere")
    db.add(foreign)
    db.flush()
    for gid in (automatic.id, foreign.id):
        settings.team_changes = [lineups.TeamChange(id=gid, rosterable=True)]
        with pytest.raises(HTTPException, match="solely"):
            lineups.configure(db, mid, settings)
    assert not automatic.rosterable


def test_linked_ministry_omission_is_per_occurrence_and_keeps_drafts_private(line_up, db, events, monkeypatch):
    from src.app.rosters import router, lineups
    from src.app.events.ministry_links import replace_for_ministry
    from fastapi import HTTPException
    mid, team, _, member, change = line_up
    series = _sunday_service(events, db)
    replace_for_ministry(db, mid, [events.get_occurrence(series.id, DAY).event_type.id])
    db.commit()
    monkeypatch.setattr(router, "require_roster", lambda *a, **kw: (db.get(Department, mid), True))
    monkeypatch.setattr(router, "accessible_rosters", lambda *args: [{"id": mid, "name": "Worship"}])

    def state(day=DAY):
        return router.staffing(series.id, day, None, events)[0]["state"]

    def require(value):
        return router.participation(mid, series.id, DAY, router.Participation(required=value), None, events)
    assert state() == "unassigned"
    require(False)
    assert state() == "not_required" and state(NEXT) == "unassigned"
    assert router.roster(mid, DAY, NEXT, None, events)["services"][0]["not_required"]
    require(True)
    assert state() == "unassigned"
    change.publish = False
    change.seats[0].person_id = None
    draft = router.save_lineup(mid, series.id, DAY, change, None, events)
    assert state() == "draft"
    with pytest.raises(HTTPException, match="assignments"):
        require(False)
    monkeypatch.setattr(router, "require_roster", lambda *a, **kw: (db.get(Department, mid), False))
    assert state() == "unassigned"
    monkeypatch.setattr(router, "require_roster", lambda *a, **kw: (db.get(Department, mid), True))
    change.revision, change.publish = draft["revision"], True
    router.save_lineup(mid, series.id, DAY, change, None, events)
    assert state() == "cover"
    duty = router.staffing(series.id, DAY, None, events)[0]["duties"][0]
    assert duty["needed"] == 1 and duty["assigned"] == 0


@pytest.mark.parametrize("whole_team", [False, True])
def test_optional_replies_keep_coverage_without_claiming_acceptance(line_up, db, events, monkeypatch, whole_team):
    from src.app.rosters import lineups, replies, router
    from src.app.users.models.database.models import User

    mid, team, _, member, change = line_up
    series = _sunday_service(events, db)
    monkeypatch.setattr(router, "require_roster", lambda *a, **kw: (db.get(Department, mid), True))
    monkeypatch.setattr(router, "accessible_rosters", lambda *args: [{"id": mid, "name": "Worship"}])

    def staffing():
        return router.staffing(series.id, DAY, None, events)[0]

    if whole_team:
        other = Person(first_name="Second singer")
        db.add(other)
        db.flush()
        db.add_all([GroupMembership(group_id=team.id, person_id=other.id),
                    User(person_id=other.id, email="singer@example.org")])
        slot = duty(db, series, mid, group=team)
        replies.publish_duty(db, slot)
        next(r for r in slot.replies if r.person_id == other.id).response = "accepted"
    else:
        seat = lineups.apply(db, mid, series.id, DAY, change)["live"][0]
        assert seat["response_expected"] is False
        slot = db.get(DutyAssignment, seat["assignment"])
    reply = next(r for r in slot.replies if r.person_id == member.person_id)
    reply.delivery = "blocked"
    db.commit()
    result = staffing()
    assert result["state"] == "rostered"
    position = result["duties"][0]
    assert position["confirmed"] == 0 and position["optional"] == 1 and not position["failed"]
    if not whole_team:
        assert not next(d for d in events.get_plan(series.id, DAY).roster_duties if d.id == slot.id).response_expected
    user = User(person_id=member.person_id, email="piano@example.org")
    db.add(user)
    db.commit()
    assert staffing()["state"] == "delivery"
    reply.delivery = "email"
    db.commit()
    assert staffing()["state"] == "pending"
    plan = events.save_plan(series.id, DAY, PlanInput(status="final", items=[SONG]))
    assert plan.status == "final" and reply.response is None
    if not whole_team:
        assert next(d for d in plan.roster_duties if d.id == slot.id).response_expected
    user.enabled = False
    reply.response = "accepted"
    db.commit()
    assert staffing()["state"] == "confirmed"
    reply.response = "declined"
    db.commit()
    assert staffing()["state"] == "cover"
