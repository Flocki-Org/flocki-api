"""Occurrence-specific handoff to the ministry that owns the roster."""
from fastapi import HTTPException
from sqlalchemy import select

from src.app.departments.models.database.models import Department
from src.app.departments.organisation import affiliations
from src.app.events.models.database.models import CoverageRequest, EventOccurrence
from src.app.notifications.models import Notice
from src.app.rosters.models import DutyAssignment, RosterOmission
from src.app.users.models.database.models import User


def roster_ministries(db, event):
    from src.app.rosters.router import linked_ministries
    ids = linked_ministries(db, event)
    ids.update(db.scalars(select(DutyAssignment.department_id).where(
        DutyAssignment.service_series_id == event.series_id,
        DutyAssignment.service_original_date == event.original_date,
        DutyAssignment.state == "published")))
    return list(db.scalars(select(Department).where(
        Department.id.in_(ids), Department.active.is_(True),
        Department.roster_enabled.is_(True)).order_by(Department.name, Department.id)))


def coverage_views(db, event, occurrence_id, ministries=None):
    from src.app.rosters.router import coverage
    if event.status == "cancelled":
        return []
    if ministries is None:
        ministries = roster_ministries(db, event)
    ids = [m.id for m in ministries]
    requests = {r.department_id: r for r in db.scalars(select(CoverageRequest).where(
        CoverageRequest.occurrence_id == occurrence_id))} if occurrence_id else {}
    rows = list(db.scalars(select(DutyAssignment).where(
        DutyAssignment.department_id.in_(ids), DutyAssignment.service_series_id == event.series_id,
        DutyAssignment.service_original_date == event.original_date, DutyAssignment.state == "published")))
    omitted = set(db.scalars(select(RosterOmission.ministry_id).where(
        RosterOmission.series == event.series_id, RosterOmission.day == event.original_date)))
    result = []
    for ministry in ministries:
        live = [row for row in rows if row.department_id == ministry.id]
        duties = coverage(db, ministry.id, live, event, False) if live else []
        # Reply expectations are informational; only missing/declined/away seats need cover.
        state = ("not_required" if ministry.id in omitted and not live else
                 "cover" if live and any(d["needs_cover"] for d in duties) else
                 "rostered" if live else "unassigned")
        pending = ministry.id in requests and state in ("unassigned", "cover")
        result.append(dict(ministry_id=ministry.id, ministry_key=ministry.ministry_key,
                           name=ministry.name, state=state, requested=pending,
                           duties=duties, can_request=False, can_open_roster=False))
    return result


def request_coverage(service, actor, series_id, original_date, ministry_id):
    from src.app.events.permissions import require_plan
    from src.app.rosters.router import require_roster
    from src.app.sermons.service import lock_occurrence
    db = service.dao.db
    plan = service.get_plan(series_id, original_date)
    require_plan(db, actor, plan, "services.edit")
    if plan.status == "final":
        require_plan(db, actor, plan, "services.finalise")
    if plan.occurrence.status == "cancelled":
        raise HTTPException(409, "This service is cancelled")
    # A recurring service may not have been materialized yet. Insert with a
    # uniqueness-safe upsert so concurrent requests don't race to create it.
    if plan.occurrence.id is None:
        from sqlalchemy.dialects.postgresql import insert as postgres_insert
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else postgres_insert
        db.execute(insert(EventOccurrence).values(
            series_id=series_id, original_date=original_date, status="scheduled"
        ).on_conflict_do_nothing(index_elements=["series_id", "original_date"]))
    occurrence = service.dao.get_occurrence(series_id, original_date)
    occurrence = lock_occurrence(db, occurrence)
    plan = service.get_plan(series_id, original_date)
    require_plan(db, actor, plan, "services.edit")
    if plan.status == "final":
        require_plan(db, actor, plan, "services.finalise")
    entry = next((r for r in plan.roster_coverage if r.ministry_id == ministry_id), None)
    if not entry or entry.state not in ("unassigned", "cover"):
        raise HTTPException(409, "This ministry does not need roster coverage")
    existing = db.scalar(select(CoverageRequest).filter_by(occurrence_id=occurrence.id, department_id=ministry_id))
    if existing:
        return plan
    positions = affiliations()
    coordinators = select(positions.c.person_id).where(
        positions.c.department_id == ministry_id, positions.c.position == "leader")
    recipients = list(db.scalars(select(User).where(User.enabled.is_(True), User.person_id.in_(coordinators))))
    def eligible(user):
        try:
            require_roster(db, user, ministry_id, write=True)
            return True
        except HTTPException:
            return False
    recipients = [user for user in recipients if eligible(user)]
    if not recipients:
        # No coordinator account: use existing authorized roster managers, never arbitrary members.
        recipients = [user for user in db.scalars(select(User).where(User.enabled.is_(True))) if eligible(user)]
    if not recipients:
        raise HTTPException(409, "No authorized roster manager has an active Flocki account")
    request = CoverageRequest(occurrence_id=occurrence.id, department_id=ministry_id, requester_id=actor.id)
    db.add(request)
    db.flush()
    db.add_all([Notice(user_id=user.id, section="ministries", kind="roster_coverage_requested",
                       target_type="roster_coverage_request", target_id=request.id) for user in recipients])
    db.commit()
    return service.get_plan(series_id, original_date)


def resolve_notice(db, actor, service, request_id):
    from src.app.rosters.router import require_roster
    from src.app.events.services.eventService import NoOccurrenceException, NoSeriesException, NoOrderOfServiceException
    request = db.get(CoverageRequest, request_id)
    if not request:
        return None
    occurrence = db.get(EventOccurrence, request.occurrence_id)
    if not occurrence:
        return None
    try:
        require_roster(db, actor, request.department_id, write=True)
        plan = service.get_plan(occurrence.series_id, occurrence.original_date)
    except (HTTPException, ValueError, NoOccurrenceException, NoSeriesException, NoOrderOfServiceException):
        return None
    entry = next((r for r in plan.roster_coverage if r.ministry_id == request.department_id), None)
    if not entry or not entry.requested:
        return None
    day = plan.occurrence.date
    return f"{entry.name} · {day:%d %b}", f"/ministries/{entry.ministry_id}/roster?start={day}"


def apply_roster_people(db, items, duties, managed_keys):
    """Copy only authoritative assignments; never mutate a duty or confirmation."""
    from src.app.rosters.service import available, reading_item_kind
    from src.app.people.models.database.models import Person
    def set_person(item, slot, *, reading=False):
        pid = slot.person_id if slot else None
        if getattr(item, "person_id", None) != pid:
            item.assignment_response = None
        item.person_id = pid
        item.person_name = None
        item.assigned_group_id = None
        if reading:
            item.roster_assignment_id = slot.id if slot else None
        if hasattr(item, "person_display_name"):
            person = db.get(Person, pid) if pid else None
            item.person_display_name = " ".join(filter(None, (person.preferred_name or person.first_name, person.last_name))) if person else None
            item.assigned_group_name = None
            item.effective_group_id = None
            item.effective_group_name = None

    if "corporate-bible-reading" in managed_keys:
        slots = {d.id: d for d in duties if d.plan_item_kind == "reading" and d.person_id and available(d)}
        rows = [i for i in items if reading_item_kind(i) == "corporate_reading"]
        seen = set()
        for item in rows:
            slot = slots.get(item.roster_assignment_id)
            if len(rows) == len(slots) == 1:
                slot = next(iter(slots.values()))
            if slot and slot.id in seen:
                slot = None
            if slot:
                seen.add(slot.id)
            set_person(item, slot, reading=True)
    if "preaching" in managed_keys:
        slots = [d for d in duties if d.person_id and available(d)
                 and db.get(Department, d.department_id).ministry_key == "preaching"]
        rows = [i for i in items if i.item_type == "sermon"]
        seen = set()
        for item in rows:
            slot = slots[0] if len(rows) == len(slots) == 1 else next(
                (d for d in slots if d.person_id == item.person_id and d.id not in seen), None)
            if slot:
                seen.add(slot.id)
            set_person(item, slot)
