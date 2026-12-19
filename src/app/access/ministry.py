"""Source-preserving role inheritance. Never infer ministry scope from a role name."""

from fastapi import HTTPException
from sqlalchemy import and_, or_, select, literal

from src.app.departments.organisation import affiliations
from src.app.access.models import MinistryBinding, MinistryPolicy, Role, RoleGrant
from src.app.departments.models.database.models import (
    AppRole,
    Department,
    DepartmentGroup,
    DepartmentPerson,
    RoleAssignment,
)
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person


def sources():
    a = affiliations()
    configured = (
        select(
            MinistryBinding.ministry_key,
            MinistryBinding.position,
            MinistryBinding.role_id,
        )
        .join(Role, Role.id == MinistryBinding.role_id)
        .where(Role.key.not_in(("superadmin", "ministry-coordinator")))
    )
    # Every appointment confers this one scoped grant. No secondary assignment to maintain.
    mandatory = (
        select(Department.ministry_key, literal("leader"), Role.id)
        .select_from(Department)
        .join(Role, Role.key == "ministry-coordinator")
        .where(Department.active.is_(True))
    )
    bindings = configured.union_all(mandatory).subquery()
    return (
        select(a, bindings.c.role_id).join(
            bindings,
            and_(
                bindings.c.ministry_key == a.c.ministry_key,
                bindings.c.position == a.c.position,
            ),
        )
    ).subquery()


def ministry_roles():
    s = sources()
    return select(s.c.person_id, s.c.role_id)


def ministry_ids(db, person_id, permission):
    """Resource checks must match the grant and its ministry on the same row."""
    if not person_id:
        return set()
    s = sources()
    return set(
        db.scalars(
            select(s.c.department_id)
            .join(RoleGrant, RoleGrant.role_id == s.c.role_id)
            .where(
                s.c.person_id == person_id,
                RoleGrant.scope == "ministry",
                RoleGrant.permission == permission,
            )
        )
    )


def roster_ids(db, person_id, *, write=False):
    if not person_id:
        return set()
    from src.app.departments.organisation import appointments

    ids = set(db.scalars(appointments(person_id))) | ministry_ids(
        db, person_id, "ministry.roster_manage"
    )
    return ids if write else ids | ministry_ids(db, person_id, "ministry.roster_view")


def coordinator_groups(db, person_id):
    from src.app.departments.organisation import links

    linked = links()
    ids = ministry_ids(db, person_id, "ministry.groups")
    if not ids:
        return set()
    return set(
        db.scalars(
            select(Group.id).where(
                Group.status == "active",
                Group.archived_at.is_(None),
                Group.id.not_in(
                    select(linked.c.group_id).where(linked.c.department_id.not_in(ids))
                ),
                or_(
                    Group.department_id.in_(ids),
                    Group.id.in_(
                        select(DepartmentGroup.group_id).where(
                            DepartmentGroup.department_id.in_(ids)
                        )
                    ),
                ),
            )
        )
    )


def explained(db, person_id):
    s = sources()
    return [
        dict(row._mapping)
        for row in db.execute(
            select(
                s.c.role_id,
                s.c.position,
                s.c.department_id,
                Department.name.label("ministry"),
                s.c.group_id,
                Group.name.label("group_name"),
            )
            .select_from(s)
            .join(Department, Department.id == s.c.department_id)
            .outerjoin(Group, Group.id == s.c.group_id)
            .where(s.c.person_id == person_id)
            .distinct()
        )
    ]


def require_context(db, ids):
    if db.scalar(
        select(RoleGrant.role_id)
        .where(
            RoleGrant.role_id.in_(ids), RoleGrant.scope.in_(("ministry", "led_group"))
        )
        .limit(1)
    ):
        raise HTTPException(
            422, "Use Ministry roles to assign ministry-scoped permissions"
        )


def role_snapshot(db):
    s = sources()
    return set(
        db.execute(
            select(
                s.c.person_id, s.c.department_id, s.c.group_id, s.c.position, Role.key
            ).join(Role, Role.id == s.c.role_id)
        ).all()
    )


def guard_changes(db):
    """Compare persisted sources across a flush, including relationship changes from imports."""
    from sqlalchemy import inspect

    from src.app.access.service import is_superadmin, lock_access_changes
    from src.app.users.models.database.models import User

    watched = (
        Department,
        Group,
        DepartmentGroup,
        DepartmentPerson,
        GroupMembership,
        RoleAssignment,
        AppRole,
    )
    changed = db.new | db.dirty | db.deleted
    if not any(
        isinstance(o, watched)
        or (
            isinstance(o, Person) and inspect(o).attrs.archived_at.history.has_changes()
        )
        for o in changed
    ):
        return
    lock_access_changes(db)
    if any(
        isinstance(
            o,
            (
                Department,
                DepartmentPerson,
                DepartmentGroup,
                GroupMembership,
                Group,
                Person,
            ),
        )
        for o in db.dirty | db.deleted
    ):
        db.info["check_leader_duties"] = True
    if not db.scalar(select(MinistryBinding.role_id).limit(1)):
        return
    uid = db.info.get("notification_actor")
    user = db.get(User, uid) if uid else None
    if user and user.enabled and is_superadmin(db, user.person_id):
        return
    # Only routine membership edits can be delegated. A group move, type change,
    # appointment or restore must never turn into an implicit grant of authority.
    ordinary = all(
        isinstance(o, GroupMembership) for o in changed if isinstance(o, watched)
    )
    from src.app.access.leadership import managed_groups

    delegated = (
        coordinator_groups(db, user.person_id) | managed_groups(db, user.person_id)
        if user and user.enabled and ordinary
        else set()
    )
    db.info["ministry_before"] = role_snapshot(db), delegated


def verify_changes(db):
    snapshot = db.info.pop("ministry_before", None)
    if snapshot is None:
        return
    before, delegated = snapshot
    for _, _, group, position, key in before ^ role_snapshot(db):
        if position == "group_lead" and group in db.info.get(
            "approved_leadership", set()
        ):
            continue
        if key != "ministry-member" or position != "member" or group not in delegated:
            raise HTTPException(
                403,
                "A Superadmin must approve changes to membership granting ministry roles",
            )


def suggested(key):
    from src.app.access.leadership import DEFAULT_TEAMS, team_role

    additional = {
        "service-leading": "service-leader",
        "eldership": "elder",
        "diaconate": "deacon",
        "worship": "team-member",
        "corporate-bible-reading": "team-member",
        "preaching": "preacher",
    }
    return {
        "leader": ["ministry-coordinator"],
        "group_lead": [team_role(key)] if key in DEFAULT_TEAMS else [],
        "member": ["ministry-member"]
        + ([additional[key]] if key in additional else []),
    }


def initialise_mapping(db, key, actor):
    """Only used when a Superadmin accepts the displayed preset on a new ministry."""
    from src.app.access.service import lock_access_changes, require_group_admin
    from src.app.audit.daos.auditDAO import AuditDAO

    lock_access_changes(db)
    require_group_admin(db, actor)
    if db.get(MinistryPolicy, key):
        return
    preset = suggested(key)
    roles = dict(db.execute(select(Role.key, Role.id)).all())
    if any(k not in roles for keys in preset.values() for k in keys):
        raise HTTPException(409, "Starter roles need to be initialised before setup")
    db.add(
        MinistryPolicy(
            ministry_key=key, revision=1, group_leaders=bool(preset["group_lead"])
        )
    )
    db.flush()
    for position, keys in preset.items():
        keys = [k for k in keys if k != "ministry-coordinator"]
        db.add_all(
            [
                MinistryBinding(ministry_key=key, position=position, role_id=roles[k])
                for k in keys
            ]
        )
    AuditDAO(db).record(
        "ministry_access",
        0,
        "initialise",
        {"type": key, "mapping": preset},
        actor_user_id=actor.user_id,
    )
