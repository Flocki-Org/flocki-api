from datetime import UTC, datetime

from sqlalchemy import func, or_, select, tuple_

from src.app.departments.ministry_types import CORPORATE_READING, WORSHIP
from src.app.departments.models.database.models import Department, DepartmentGroup

from src.app.groups.models.database.models import Group
from src.app.rosters.models import DutyAssignment


def ministry_groups(department_id):
    linked = select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == department_id)
    return select(Group.id).where(Group.status == "active", or_(
        Group.department_id == department_id, Group.id.in_(linked),
    ))


def worship_plan_groups(db):
    """Planner options do not require reading the full group directory."""
    ministry = db.scalar(select(Department).where(Department.ministry_key == WORSHIP, Department.active.is_(True)))
    if ministry is None:
        return None, {}
    groups = db.scalars(select(Group).where(Group.id.in_(ministry_groups(ministry.id)))
                        .order_by(func.lower(Group.name), Group.id))
    return ministry, {group.id: group for group in groups}


def rostered_worship_team(ministry, groups, duties):
    """Several duties may name the same team; different eligible teams are ambiguous."""
    if ministry is None or not ministry.roster_enabled:
        return None
    candidates = {duty.group_id for duty in duties if duty.department_id == ministry.id
                  and duty.plan_item_kind is None and duty.response not in ("declined", "withdrawn") and duty.group_id in groups}
    return groups[next(iter(candidates))] if len(candidates) == 1 else None


def enabled_duties():
    return (Department.active.is_(True), Department.roster_enabled.is_(True),
            or_(DutyAssignment.plan_item_kind.is_(None), Department.ministry_key == CORPORATE_READING))


def published_for_service(db, series_id, original_date):
    return list(db.scalars(select(DutyAssignment).join(Department).where(
        *enabled_duties(),
        DutyAssignment.service_series_id == series_id,
        DutyAssignment.service_original_date == original_date,
        DutyAssignment.state == "published",
    ).order_by(DutyAssignment.id)))


def personal_response(slot, person_id=None):
    """Read legacy assignee answers, but never treat publication as a reply."""
    pid = person_id or slot.person_id
    for reply in getattr(slot, "replies", ()):
        if reply.person_id == pid:
            return reply.response
    if pid and pid == slot.person_id and slot.response_source == "assignee":
        return slot.response
    return None


def available(slot):
    # Explicit replies supersede any legacy assignment state.
    return (personal_response(slot) or slot.response) not in ("declined", "withdrawn")


def auto_accept(assignment):
    """Legacy scheduling default, retained for pre-RSVP compatibility tests."""
    assignment.state = "published"
    assignment.response = "accepted"
    assignment.response_source = "automatic"
    assignment.responded_at = datetime.now(UTC).replace(tzinfo=None)


def reading_item_kind(item):
    # A legacy row explicitly linked to Bible Readers is already a corporate reading.
    if item.item_type == "reading" and getattr(item, "roster_assignment_id", None):
        return "corporate_reading"
    return item.item_type


def reading_match(items, assignments):
    """A singleton match only. Never infer a match from row order or title text."""
    slots = [slot for slot in assignments if slot.plan_item_kind == "reading" and slot.person_id
             and available(slot)]
    readings = [item for item in items if reading_item_kind(item) == "corporate_reading"]
    if len(slots) != 1 or len(readings) != 1:
        return None
    item = readings[0]
    if item.person_id or (item.person_name or "").strip() or item.assigned_group_id:
        return None
    return item, slots[0]


def with_roster_counts(db, occurrences):
    keys = {(row.series_id, row.original_date) for row in occurrences if row.status != "cancelled"}
    if not keys:
        return occurrences
    series, day = DutyAssignment.service_series_id, DutyAssignment.service_original_date
    counts = {(series_id, original_day): count for series_id, original_day, count in db.execute(
        select(series, day, func.count(DutyAssignment.id)).join(Department).where(
            *enabled_duties(),
            DutyAssignment.state == "published", tuple_(series, day).in_(sorted(keys)),
        ).group_by(series, day)
    )}
    for row in occurrences:
        if row.status != "cancelled":
            row.roster_duty_count = counts.get((row.series_id, row.original_date), 0)
    return occurrences


def led_ministry_ids(db, person_id):
    if person_id is None:
        return []
    from src.app.departments.models.database.models import AppRole, Department, RoleAssignment
    return sorted(set(db.scalars(select(AppRole.department_id).join(RoleAssignment).join(
        Department, Department.id == AppRole.department_id,
    ).where(RoleAssignment.person_id == person_id, RoleAssignment.scope_key == "ministry",
            AppRole.kind == "ministry_leader", Department.active.is_(True)))))
