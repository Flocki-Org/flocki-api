"""Group assignments give access only while the group and membership are active."""
from sqlalchemy import select

from src.app.departments.ministry_types import BIBLE_STUDY
from src.app.departments.models.database.models import AppRole, Department, RoleAssignment
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.people.models.database.models import Person


def study_groups(db, person_id):
    if person_id is None:
        return set()
    return set(db.scalars(select(Group.id).join(Department, Department.id == Group.department_id)
        .join(GroupMembership, GroupMembership.group_id == Group.id)
        .join(Person, Person.id == GroupMembership.person_id)
        .join(GroupRole, GroupRole.id == GroupMembership.role_id)
        .where(Department.ministry_key == BIBLE_STUDY, Department.active.is_(True),
               Group.status == "active", GroupMembership.person_id == person_id,
               GroupMembership.status == "active", Person.archived_at.is_(None), GroupRole.designation == "main-leader",
               GroupRole.is_leader.is_(True), GroupRole.active.is_(True))))


def administered_groups(db, person_id):
    if person_id is None:
        return set()
    return set(db.scalars(select(RoleAssignment.group_id).join(AppRole).join(Group, Group.id == RoleAssignment.group_id)
        .where(RoleAssignment.person_id == person_id, AppRole.kind == "group_administrator", Group.status == "active")))


def study_people(db, person_id):
    groups = study_groups(db, person_id)
    if not groups:
        return set()
    return set(db.scalars(select(GroupMembership.person_id).join(Person)
        .where(GroupMembership.group_id.in_(groups), GroupMembership.status == "active", Person.archived_at.is_(None))))
