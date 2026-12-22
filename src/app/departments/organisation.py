"""Church responsibilities are derived from people and appointments, without any login or permission joins."""

from sqlalchemy import select, literal, union_all
from src.app.departments.ministry_types import GROUP_IDENTITIES, IDENTITY_LABELS
from src.app.departments.models.database.models import (
    Department,
    DepartmentGroup,
    DepartmentPerson,
    RoleAssignment,
    AppRole,
)
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.people.models.database.models import Person


def links():
    return (
        select(Group.id.label("group_id"), Group.department_id)
        .where(Group.department_id.is_not(None))
        .union(select(DepartmentGroup.group_id, DepartmentGroup.department_id))
    ).subquery()


def owners(db, gid):
    link = links()
    return list(
        db.scalars(
            select(Department)
            .join(link, link.c.department_id == Department.id)
            .where(link.c.group_id == gid)
        )
    )


def memberships():
    return (
        select(GroupMembership.person_id, GroupMembership.group_id)
        .select_from(GroupMembership)
        .join(GroupMembership.group)
        .join(GroupMembership.person)
        .where(
            GroupMembership.status == "active",
            GroupMembership.date_left.is_(None),
            Group.status == "active",
            Group.archived_at.is_(None),
            Person.archived_at.is_(None),
        )
    )


def automatic_sources():
    """Map each combined group to its active source groups, including legacy links."""
    link = links()
    combined = Group.__table__.alias("combined")
    return (select(combined.c.id.label("group_id"), Group.id.label("source_id"))
            .select_from(combined)
            .join(link, link.c.department_id == combined.c.department_id)
            .join(Group, Group.id == link.c.group_id)
            .where(combined.c.automatic.is_(True), combined.c.status == "active",
                   Group.automatic.is_(False), Group.status == "active", Group.archived_at.is_(None)))


def audience_memberships():
    # Communication audiences never participate in inherited access or ministry identity.
    sources = automatic_sources().subquery()
    return memberships().union(
        memberships().with_only_columns(GroupMembership.person_id, sources.c.group_id)
        .join(sources, sources.c.source_id == GroupMembership.group_id))


def audience_ids(person_id):
    audience = audience_memberships().subquery()
    return select(audience.c.group_id).where(audience.c.person_id == person_id)


def group_ids(person_id):
    return (
        memberships()
        .with_only_columns(GroupMembership.group_id)
        .where(GroupMembership.person_id == person_id)
    )


def group_members(group_id):
    sources = automatic_sources().subquery()
    return (memberships().with_only_columns(GroupMembership.person_id)
            .where((GroupMembership.group_id == group_id) | GroupMembership.group_id.in_(
                select(sources.c.source_id).where(sources.c.group_id == group_id)))
            .distinct())


def main_leaders():
    return (
        memberships()
        .join(GroupMembership.role)
        .where(
            GroupRole.designation == "main-leader",
            GroupRole.is_leader.is_(True),
            GroupRole.active.is_(True),
        )
    )


def standalone_leaders():
    return main_leaders().where(
        GroupMembership.group_id.not_in(select(links().c.group_id))
    )


def affiliations():
    link = links()
    active = memberships().subquery()
    groups = select(
        active.c.person_id,
        link.c.department_id,
        literal("member").label("position"),
        active.c.group_id,
    ).join(link, link.c.group_id == active.c.group_id)
    direct = select(
        DepartmentPerson.person_id,
        DepartmentPerson.department_id,
        literal("member"),
        literal(None),
    ).where(
        DepartmentPerson.department_id.not_in(
            select(Department.id).where(Department.ministry_key.in_(GROUP_IDENTITIES))
        )
    )
    leaders = (
        select(
            RoleAssignment.person_id,
            AppRole.department_id,
            literal("leader"),
            literal(None),
        )
        .join(AppRole, AppRole.id == RoleAssignment.role_id)
        .where(
            RoleAssignment.scope_key == "ministry",
            RoleAssignment.group_id.is_(None),
            AppRole.kind == "ministry_leader",
        )
    )
    lead = main_leaders().subquery()
    team = select(
        lead.c.person_id, link.c.department_id, literal("group_lead"), lead.c.group_id
    ).join(link, link.c.group_id == lead.c.group_id)
    rows = union_all(groups, direct, leaders, team).subquery()
    return (
        select(rows, Department.ministry_key)
        .join(Department, Department.id == rows.c.department_id)
        .join(Person, Person.id == rows.c.person_id)
        .where(Department.active.is_(True), Person.archived_at.is_(None))
    ).subquery()


def member_ids(department_id=None, *, key=None):
    if department_id is None and key is None:
        raise ValueError("Specify a ministry or a type")
    a = affiliations()
    query = select(a.c.person_id).where(a.c.position == "member")
    if key is not None:
        query = query.where(a.c.ministry_key == key)
    if department_id is not None:
        query = query.where(a.c.department_id == department_id)
    return query.distinct()


def functions(db, person_id):
    if not person_id:
        return []
    a = affiliations()
    return [
        dict(
            r._mapping,
            identity_label=IDENTITY_LABELS.get(r.ministry_key)
            if r.position == "member"
            else None,
        )
        for r in db.execute(
            select(
                a.c.ministry_key,
                a.c.department_id,
                Department.name.label("ministry"),
                a.c.position,
                a.c.group_id,
                Group.name.label("group_name"),
            )
            .select_from(a)
            .join(Department, Department.id == a.c.department_id)
            .outerjoin(Group, Group.id == a.c.group_id)
            .where(a.c.person_id == person_id)
            .order_by(Department.name, Group.name, a.c.position)
        )
    ]


def belongs(db, person_id, key):
    return bool(
        person_id
        and db.scalar(
            select(Person.id).where(
                Person.id == person_id, Person.id.in_(member_ids(key=key))
            )
        )
    )


def appointments(person_id):
    return (
        select(AppRole.department_id)
        .join(RoleAssignment, RoleAssignment.role_id == AppRole.id)
        .join(Department, Department.id == AppRole.department_id)
        .join(Person, Person.id == RoleAssignment.person_id)
        .where(
            RoleAssignment.person_id == person_id,
            RoleAssignment.scope_key == "ministry",
            RoleAssignment.group_id.is_(None),
            AppRole.kind == "ministry_leader",
            Department.active.is_(True),
            Person.archived_at.is_(None),
        )
    )
