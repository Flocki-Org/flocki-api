from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import event, select
from sqlalchemy.dialects import postgresql

from src.app.departments.models.database.models import Department
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.events.routers.event import get_plan
from src.app.rosters.models import DutyAssignment
from src.app.rosters.replies import record
from src.app.rosters.router import (
    DutyInput,
    DutyChange,
    Batch,
    publish,
    edit_slot,
    create_slot,
    save_quick_assignments,
)
from src.app.users.models.database.models import User
from test_events_services import db, events, _sunday_service
from test_rbac_planning import actor_factory, rejected


def test_leader_publish_replace_decline_and_scope(db, events, actor_factory):
    first = actor_factory("rostered-service-leader")
    second = actor_factory("rostered-service-leader")
    admin = db.scalar(select(User).where(User.email == "plan-admin@example.test"))
    actor = SimpleNamespace(person_id=admin.person_id, user_id=admin.id)
    series = _sunday_service(events, db)
    day = date(2026, 11, 1)
    assert not events.get_plan(series.id, day).leading_ministry_id
    ministry = Department(name="Sunday", ministry_key="service-leading", roster_enabled=True)
    db.add(ministry)
    db.flush()
    for person in [first, second]:
        db.add(GroupMembership(group=Group(name="Sunday team", department_id=ministry.id), person_id=person.person_id))
    db.commit()
    payload = DutyInput(
        label="Lead", service_series_id=series.id, service_original_date=day, person_id=first.person_id
    )
    row = save_quick_assignments(events, ministry, [payload])[0]
    rejected(get_plan, series.id, day, events, first)
    with pytest.raises(HTTPException):
        create_slot(ministry.id, payload, actor, events)

    def post(item):
        # SQLite omits row locks. Check the actual publish statements using PostgreSQL's dialect.
        locks = []

        def capture_lock(conn, clauseelement, multiparams, params, execution_options):
            if getattr(clauseelement, "is_select", False):
                sql = str(clauseelement.compile(dialect=postgresql.dialect()))
                if "FROM event_occurrences " in sql and "FOR UPDATE" in sql:
                    locks.append(sql)

        bind = db.get_bind()
        event.listen(bind, "before_execute", capture_lock)
        try:
            batch = Batch(slots=[dict(id=item["id"], revision=item["revision"])])
            result = publish(ministry.id, batch, actor, events)[0]
        finally:
            event.remove(bind, "before_execute", capture_lock)
        assert locks
        assert all(sql.rstrip().endswith("FOR UPDATE OF event_occurrences") for sql in locks)
        return result

    current = post(row)
    assert current["response_expected"] is True
    assert events.get_plan(series.id, day).leader_response_expected is True
    assert get_plan(series.id, day, events, first).can_finalise
    rejected(get_plan, series.id, date(2026, 11, 8), events, first)
    old = db.get(DutyAssignment, current["id"])
    record(db, old, first.person_id, "tentative")
    assert get_plan(series.id, day, events, first).leader_reply == "tentative"
    new = edit_slot(
        ministry.id,
        old.id,
        DutyChange(**{**payload.model_dump(), "person_id": second.person_id}, revision=old.revision),
        actor,
        events,
    )
    assert get_plan(series.id, day, events, first).can_edit
    rejected(get_plan, series.id, day, events, second)
    post(new)
    assert old.state == "cancelled" and old.replies[0].response == "tentative"
    rejected(get_plan, series.id, day, events, first)
    assert get_plan(series.id, day, events, second).can_edit
    record(db, db.get(DutyAssignment, new["id"]), second.person_id, "declined")
    rejected(get_plan, series.id, day, events, second)
    plan = events.get_plan(series.id, day)
    assert plan.leader_reply == "declined" and not plan.service_leader


def test_legacy_import_reuses_group_is_repeatable_and_never_invites(db, events, actor_factory):
    from datetime import timedelta
    from src.app.events.models.database.models import MinistryRosterSettings
    from src.app.events.routers.event import preview_leaders, migrate_leaders
    from src.app.groups.models.database.models import Group, GroupMembership
    from src.app.rosters.models import DutyReply

    first = actor_factory("rostered-service-leader")
    admin = db.scalar(select(User).where(User.email == "plan-admin@example.test"))
    day = date.today() + timedelta(days=7 - date.today().isoweekday() + 7)
    series = _sunday_service(events, db, start_date=day)
    team = Group(name="Sunday leads")
    db.add(team)
    db.flush()
    configured = MinistryRosterSettings(purpose="service_leaders", group_id=team.id)
    db.add_all([configured, GroupMembership(group=team, person_id=first.person_id)])
    events._materialise(events.dao.get_series(series.id), day, commit=False).service_leader_id = first.person_id
    db.commit()
    ministry = Department(name="Leads", ministry_key="service-leading", roster_enabled=True)
    db.add(ministry)
    db.commit()
    rejected(preview_leaders, events, first)
    preview = preview_leaders(events, admin)
    assert preview["assignments"][0]["eligible"] and preview["link"]
    assert migrate_leaders(preview["revision"], events, admin)["imported"] == 1
    assert db.get(Group, configured.group_id).department_id == ministry.id
    assert db.scalar(select(DutyReply)) is None
    assert get_plan(series.id, day, events, first).leader_slot_id
    preview = preview_leaders(events, admin)
    assert not preview["link"] and not preview["assignments"]
    assert migrate_leaders(preview["revision"], events, admin)["imported"] == 0
    assert len(list(db.scalars(select(DutyAssignment)))) == 1


def test_plan_and_roster_share_a_single_writer_and_final_plan_review(db, events, actor_factory):
    from src.app.events.models.events import PlanInput, ServiceLeaderAssignment
    from src.app.events.routers.event import assign_service_leader, confirm_leader
    from src.app.events.permissions import visible_occurrences, visible_series_ids

    first = actor_factory("rostered-service-leader")
    second = actor_factory("rostered-service-leader")
    admin = db.scalar(select(User).where(User.email == "plan-admin@example.test"))
    series = _sunday_service(events, db)
    day = date(2026, 11, 1)
    change = ServiceLeaderAssignment(person_id=first.person_id)
    rejected(assign_service_leader, series.id, day, change, events, admin)
    ministry = Department(name="Leads", ministry_key="service-leading", roster_enabled=True)
    db.add(ministry)
    db.flush()
    for user in (first, second):
        db.add(GroupMembership(group=Group(name="Sunday team", department_id=ministry.id), person_id=user.person_id))
    db.commit()
    rejected(assign_service_leader, series.id, day, change, events, first)
    assign_service_leader(series.id, day, change, events, admin)
    plan = get_plan(series.id, day, events, admin)
    assert plan.leader_slot_id and plan.can_assign_leader
    assert visible_series_ids(db, first) == {series.id}
    assert len(visible_occurrences(db, first, [plan.occurrence])) == 1
    assert not visible_series_ids(db, second)
    events.save_plan(series.id, day, PlanInput(status="final", items=[dict(item_type="prayer", title="Opening")]))
    replace = ServiceLeaderAssignment(
        person_id=second.person_id, slot_id=plan.leader_slot_id, revision=plan.leader_revision
    )
    assign_service_leader(series.id, day, replace, events, admin)
    with pytest.raises(HTTPException) as stale:
        assign_service_leader(series.id, day, replace, events, admin)
    assert stale.value.status_code == 409
    plan = get_plan(series.id, day, events, second)
    assert plan.leader_review and plan.final_leader_name and plan.status == "final"
    confirm_leader(
        series.id,
        day,
        ServiceLeaderAssignment(person_id=second.person_id, slot_id=plan.leader_slot_id),
        events,
        admin,
    )
    assert not events.get_plan(series.id, day).leader_review
    events.cancel_occurrence(series.id, day)
    events.restore_occurrence(series.id, day)
    assert not visible_series_ids(db, second)
    assert db.get(DutyAssignment, plan.leader_slot_id).state == "cancelled"


def test_revoked_membership_invalidates_upcoming_invitation_even_after_rejoining(db, events, actor_factory):
    from datetime import timedelta
    from src.app.events.models.events import ServiceLeaderAssignment
    from src.app.events.routers.event import assign_service_leader
    from src.app.rosters.replies import current

    person = actor_factory("rostered-service-leader")
    admin = db.scalar(select(User).where(User.email == "plan-admin@example.test"))
    day = date.today() + timedelta(days=14 - date.today().isoweekday())
    series = _sunday_service(events, db, start_date=day)
    department = Department(name="Leads", ministry_key="service-leading", roster_enabled=True)
    db.add(department)
    db.flush()
    link = GroupMembership(group=Group(name="Team", department_id=department.id), person_id=person.person_id)
    db.add(link)
    db.commit()
    assign_service_leader(series.id, day, ServiceLeaderAssignment(person_id=person.person_id), events, admin)
    slot = db.scalar(select(DutyAssignment).where(DutyAssignment.department_id == department.id))
    assert current(events, slot.id, person.person_id)
    from src.app.rosters.replies import my_assignments
    assert my_assignments(events, person, 0)["assignments"][0]["series_id"] == series.id
    db.delete(link)
    db.commit()
    assert slot.response == "withdrawn"
    db.add(GroupMembership(group=Group(name="Team", department_id=department.id), person_id=person.person_id))
    db.commit()
    assert current(events, slot.id, person.person_id) is None
    rejected(get_plan, series.id, day, events, person)
