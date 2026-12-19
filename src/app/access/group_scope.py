"""Group assignments give access only while the group and membership are active."""
from sqlalchemy import select

from src.app.departments.ministry_types import BIBLE_STUDY
from src.app.departments.models.database.models import AppRole, Department, RoleAssignment
from src.app.groups.models.database.models import Group


def study_groups(db, person_id):
    if person_id is None:
        return set()
    from src.app.departments.organisation import main_leaders, links
    link = links()
    lead = main_leaders().subquery()
    return set(db.scalars(select(lead.c.group_id).select_from(lead)
        .join(link, link.c.group_id == lead.c.group_id).join(Department, Department.id == link.c.department_id)
        .where(Department.ministry_key==BIBLE_STUDY,Department.active.is_(True),lead.c.person_id==person_id)))


def administered_groups(db, person_id):
    if person_id is None:
        return set()
    return set(db.scalars(select(RoleAssignment.group_id).join(AppRole).join(Group, Group.id == RoleAssignment.group_id)
        .where(RoleAssignment.person_id == person_id, AppRole.kind == "group_administrator", Group.status == "active")))


def study_people(db, person_id):
    groups = study_groups(db, person_id)
    if not groups:
        return set()
    from src.app.departments.organisation import memberships
    active = memberships().subquery()
    return set(db.scalars(select(active.c.person_id).where(active.c.group_id.in_(groups))))
