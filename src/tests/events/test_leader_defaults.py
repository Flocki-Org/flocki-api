from datetime import date

from src.app.departments.models.database.models import Department
from src.app.events.models.events import PlanInput, PlanItemInput, ServiceLeaderAssignment
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.rosters import leading
from test_events_services import db, events, _sunday_service

D = date


def _leader(events, db, series, day):
    leader = Person(first_name="Ada", last_name="Leader")
    other = Person(first_name="Sam", last_name="Reader")
    ministry = Department(name="Sunday team", ministry_key="service-leading", roster_enabled=False)
    team = Group(name="A", department=ministry)
    db.add_all([leader, other, team])
    db.flush()
    db.add(GroupMembership(group=team, person_id=leader.id))
    db.commit()
    leading.change(events, ministry, series.id, day, ServiceLeaderAssignment(person_id=leader.id))
    return leader, other, ministry


def _default_items(**overrides):
    rows = [
        PlanItemInput(item_type="call_to_worship_reading", title="Call to Worship"),
        PlanItemInput(item_type="reading", scripture_reference="Romans 8"),
        PlanItemInput(item_type="notices"),
        PlanItemInput(item_type="communion"),
        PlanItemInput(item_type="offering"),
        PlanItemInput(item_type="prayer", title="Corporate prayer"),
        PlanItemInput(item_type="prayer", title="Opening prayer"),
        PlanItemInput(item_type="corporate_reading", scripture_reference="Psalm 23"),
        PlanItemInput(item_type="custom", title="Call to Worship"),
    ]
    for item in rows:
        for key, value in overrides.items():
            setattr(item, key, value)
    return rows


def test_unassigned_leader_items_default_when_the_leader_is_already_set(events, db):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    leader, other, _ = _leader(events, db, series, day)
    plan = events.save_plan(series.id, day, PlanInput(items=_default_items()))
    assigned = {item.title or item.item_type: item.person_id for item in plan.items}
    assert plan.items[0].item_type == "call_to_worship_reading"
    assert plan.items[0].person_id == leader.id
    assert assigned["reading"] == leader.id
    assert assigned["notices"] == leader.id
    assert assigned["communion"] == leader.id
    assert assigned["offering"] == leader.id
    assert assigned["Corporate prayer"] == leader.id
    assert assigned["Opening prayer"] == leader.id
    assert assigned["corporate_reading"] is None
    assert plan.items[8].item_type == "custom"
    assert plan.items[8].person_id is None
    assert plan.items[1].person_display_name == "Ada Leader"
    assert other.id != leader.id


def test_leader_set_after_the_plan_fills_unassigned_items(events, db):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    events.save_plan(series.id, day, PlanInput(items=_default_items()))
    leader, _, ministry = _leader(events, db, series, day)
    plan = events.get_plan(series.id, day)
    assert plan.service_leader.id == leader.id
    assert [item.person_id for item in plan.items[:7]] == [leader.id] * 7
    assert plan.items[7].person_id is None
    assert plan.items[8].person_id is None
    leading.change(events, ministry, series.id, day, ServiceLeaderAssignment(person_id=None))
    kept = events.get_plan(series.id, day)
    assert kept.service_leader is None
    assert [item.person_id for item in kept.items[:7]] == [leader.id] * 7


def test_item_added_after_the_leader_is_set_defaults_to_the_leader(events, db):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    leader, _, _ = _leader(events, db, series, day)
    events.save_plan(series.id, day, PlanInput(items=[PlanItemInput(item_type="song", title="Doxology")]))
    plan = events.save_plan(series.id, day, PlanInput(items=[
        PlanItemInput(item_type="song", title="Doxology"),
        PlanItemInput(item_type="notices"),
        PlanItemInput(item_type="prayer", title="Corporate prayer"),
        PlanItemInput(item_type="call_to_worship_reading"),
        PlanItemInput(item_type="reading"),
        PlanItemInput(item_type="communion"),
        PlanItemInput(item_type="offering"),
    ]))
    assert plan.items[0].person_id is None
    assert [item.person_id for item in plan.items[1:]] == [leader.id] * 6


def test_item_already_assigned_to_someone_else_stays_unchanged(events, db):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    leader, other, _ = _leader(events, db, series, day)
    plan = events.save_plan(series.id, day, PlanInput(items=[
        PlanItemInput(item_type="reading", person_id=other.id),
        PlanItemInput(item_type="notices", person_name="Guest host"),
        PlanItemInput(item_type="communion", person_id=other.id),
        PlanItemInput(item_type="offering", person_id=other.id),
        PlanItemInput(item_type="prayer", title="Corporate prayer", person_id=other.id),
        PlanItemInput(item_type="call_to_worship_reading", person_id=other.id),
        PlanItemInput(item_type="reading", title="Unassigned reading"),
    ]))
    assert [item.person_id for item in plan.items[:6]] == [other.id, None, other.id, other.id, other.id, other.id]
    assert plan.items[1].person_name == "Guest host"
    assert plan.items[6].person_id == leader.id


def test_changed_or_cleared_leader_default_stays_editable(events, db):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    leader, other, _ = _leader(events, db, series, day)
    plan = events.save_plan(series.id, day, PlanInput(items=_default_items()))
    assert plan.items[5].person_id == leader.id
    assert plan.items[6].person_id == leader.id
    saved = events.save_plan(series.id, day, PlanInput(items=[
        PlanItemInput(item_type="prayer", title="Opening prayer", person_id=other.id, skip_leader_default=True),
        PlanItemInput(item_type="prayer", title="Corporate prayer", skip_leader_default=True),
        PlanItemInput(item_type="notices", person_name="Guest host", skip_leader_default=True),
        PlanItemInput(item_type="offering"),
        PlanItemInput(item_type="call_to_worship_reading", skip_leader_default=True),
    ]))
    assert saved.items[0].person_id == other.id
    assert saved.items[1].person_id is None
    assert saved.items[2].person_name == "Guest host"
    assert saved.items[3].person_id == leader.id
    assert saved.items[4].person_id is None
    reloaded = events.get_plan(series.id, day)
    assert reloaded.items[0].person_id == other.id
    assert reloaded.items[1].person_id is None
    assert reloaded.items[1].skip_leader_default is True
    assert reloaded.items[2].person_name == "Guest host"
    assert reloaded.items[3].person_id == leader.id
    assert reloaded.items[4].person_id is None
    assert reloaded.items[4].skip_leader_default is True


def test_custom_item_titled_call_to_worship_does_not_default_from_its_title(events, db):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    leader, _, _ = _leader(events, db, series, day)
    plan = events.save_plan(series.id, day, PlanInput(items=[
        PlanItemInput(item_type="custom", title="Call to Worship"),
        PlanItemInput(item_type="reading", title="Call to worship"),
    ]))
    assert plan.items[0].person_id is None
    assert plan.items[1].person_id == leader.id
