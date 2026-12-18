"""A preaching roster defaults the single sermon on the exact service occurrence."""
from fastapi import HTTPException
from sqlalchemy import or_, select

from src.app.departments.ministry_types import PREACHING
from src.app.departments.models.database.models import Department, DepartmentGroup, DepartmentPerson
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment
from src.app.rosters.replies import publish_duty
from src.app.rosters.service import available


def preaching_slot(db, series_id, original_date, *, lock=False):
    query = (select(DutyAssignment).join(Department).join(Person, Person.id == DutyAssignment.person_id)
             .where(Department.ministry_key == PREACHING, Department.active.is_(True), Department.roster_enabled.is_(True),
                    DutyAssignment.service_series_id == series_id, DutyAssignment.service_original_date == original_date,
                    DutyAssignment.state == "published",
                    Person.archived_at.is_(None)).order_by(DutyAssignment.id).limit(2))
    if lock:
        query = query.with_for_update(of=DutyAssignment).execution_options(populate_existing=True)
    slots = list(db.scalars(query))
    return slots[0] if len(slots) == 1 and available(slots[0]) else None


def preacher_values(db, slot):
    if not slot:
        return None
    person = db.get(Person, slot.person_id)
    if not person:
        return None
    return dict(assignment_id=slot.id, revision=slot.revision, person_id=person.id,
                name=" ".join(filter(None, (person.preferred_name or person.first_name, person.last_name))) or "Rostered preacher")


def single_sermon(rows):
    matches = [row for row in rows if row.item_type == "sermon"]
    return matches[0] if len(matches) == 1 else None


def eligible_member(db, ministry_id, person_id):
    if not person_id:
        return False
    direct = select(DepartmentPerson.person_id).where(DepartmentPerson.department_id == ministry_id)
    linked_groups = select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == ministry_id)
    grouped = (select(GroupMembership.person_id).join(Group, Group.id == GroupMembership.group_id)
               .where(GroupMembership.status == "active", Group.status == "active",
                      or_(Group.department_id == ministry_id, Group.id.in_(linked_groups))))
    return db.scalar(select(Person.id).where(Person.id == person_id, Person.archived_at.is_(None),
                                              or_(Person.id.in_(direct), Person.id.in_(grouped)))) is not None


def reconcile_preaching_slot(db, occurrence, item, expected):
    """Only the reviewed, unambiguous occurrence and slot can be changed."""
    if not item or not expected:
        return
    slot = preaching_slot(db, occurrence.series_id, occurrence.original_date, lock=True)
    if not slot or slot.id != expected.assignment_id or slot.revision != expected.revision:
        raise HTTPException(409, "The preaching roster changed. Reload the service plan and review the preacher before finalising.")
    if item.person_id != slot.person_id and not item.assigned_group_id and eligible_member(db, slot.department_id, item.person_id):
        slot.person_id = item.person_id
        slot.revision += 1
        publish_duty(db, slot)
