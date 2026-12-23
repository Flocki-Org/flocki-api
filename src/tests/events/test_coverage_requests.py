from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from src.app.departments.models.database.models import Department, AppRole, RoleAssignment, DepartmentPerson
from src.app.events.ministry_links import link_defaults_for_ministry
from src.app.events.models.database.models import CoverageRequest
from src.app.events.routers.event import get_plan, request_plan_coverage
from src.app.notifications.models import Notice
from src.app.rosters.models import DutyAssignment, RosterOmission
from src.app.rosters.coverage_requests import resolve_notice
from test_events_services import _sunday_service, db, events
from test_rbac_planning import actor_factory


def test_coverage_request_targets_only_coordinator_and_resolves_on_publication(db, events, actor_factory):
    editor = actor_factory("service-leader")
    coordinator = actor_factory("no-role")
    outsider = actor_factory("no-role")
    ministry = Department(name="Bible readers", ministry_key="corporate-bible-reading", roster_enabled=True)
    db.add(ministry)
    db.flush()
    link_defaults_for_ministry(db, ministry.id, ministry.ministry_key)
    role = AppRole(name="Readers coordinator", kind="ministry_leader", department_id=ministry.id)
    db.add(role); db.flush()
    db.add(RoleAssignment(role_id=role.id, person_id=coordinator.person_id, scope_key="ministry"))
    db.add(DepartmentPerson(department_id=ministry.id, person_id=coordinator.person_id))
    db.commit()
    series = _sunday_service(events, db)
    day = date(2026, 11, 1)
    plan = get_plan(series.id, day, events, editor)
    entry = next(r for r in plan.roster_coverage if r.ministry_id == ministry.id)
    assert entry.can_request and not entry.requested and entry.state == "unassigned"
    with pytest.raises(HTTPException) as denied:
        request_plan_coverage(series.id, day, ministry.id, events, outsider)
    assert denied.value.status_code == 403
    updated = request_plan_coverage(series.id, day, ministry.id, events, editor)
    assert next(r for r in updated.roster_coverage if r.ministry_id == ministry.id).requested
    request_plan_coverage(series.id, day, ministry.id, events, editor)
    requests = list(db.scalars(select(CoverageRequest)))
    assert len(requests) == 1
    notices = list(db.scalars(select(Notice).where(Notice.target_type == "roster_coverage_request")))
    assert [n.user_id for n in notices] == [coordinator.id]
    assert resolve_notice(db, outsider, events, requests[0].id) is None
    assert resolve_notice(db, coordinator, events, requests[0].id)[1].startswith(f"/ministries/{ministry.id}/roster")
    db.add(DutyAssignment(department_id=ministry.id, service_series_id=series.id, service_original_date=day,
                          label="Scripture reading", plan_item_kind="reading", person_id=coordinator.person_id,
                          state="published"))
    db.commit()
    updated = get_plan(series.id, day, events, editor)
    entry = next(r for r in updated.roster_coverage if r.ministry_id == ministry.id)
    assert entry.state == "rostered" and not entry.can_request and not entry.requested
    assert resolve_notice(db, coordinator, events, requests[0].id) is None
    with pytest.raises(HTTPException) as covered:
        request_plan_coverage(series.id, day, ministry.id, events, editor)
    assert covered.value.status_code == 409
    db.rollback()
    next_day = date(2026, 11, 8)
    db.add(RosterOmission(ministry_id=ministry.id, series=series.id, day=next_day))
    db.commit()
    assert next(r for r in get_plan(series.id, next_day, events, editor).roster_coverage if r.ministry_id == ministry.id).state == "not_required"
    with pytest.raises(HTTPException) as omitted:
        request_plan_coverage(series.id, next_day, ministry.id, events, editor)
    assert omitted.value.status_code == 409
