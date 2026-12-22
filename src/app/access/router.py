from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from src.app.access.leadership import (
    DEFAULT_TEAMS,
    TEAM_ROLES,
    team_role,
    managed_groups,
)
from src.app.access.catalog import CATALOGUE
from src.app.access.ministry import coordinator_groups, suggested
from src.app.departments.organisation import affiliations, links, owners
from src.app.access.models import (
    GroupAccessRole,
    MembershipRequest,
    MinistryBinding,
    MinistryPolicy,
    PersonRole,
    Role,
)
from src.app.access.service import (
    PersonAccessView,
    RoleIdsInput,
    RoleInput,
    RoleView,
    StandaloneAccessView,
    delete_role,
    get_person_access,
    get_role_view,
    get_standalone_access,
    lock_access_changes,
    require_global,
    require_group_admin,
    save_role,
    set_person_roles,
    set_standalone_roles,
)
from src.app.audit.daos.auditDAO import AuditDAO
from src.app.database import get_db
from src.app.departments.ministry_types import BUILTIN_TYPES
from src.app.departments.models.database.models import Department
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.groups.services.groupService import AddGroupMember, GroupService
from src.app.notifications.models import Notice
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User
from src.app.users.routers.login import get_current_user

router = APIRouter(prefix="/access", tags=["Access management"])


@router.get("/permissions")
def permissions(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return list(CATALOGUE.values())


@router.get("/roles", response_model=list[RoleView])
def roles(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return [
        get_role_view(role)
        for role in db.scalars(select(Role).order_by(Role.system.desc(), Role.name_key))
    ]


@router.post("/roles", response_model=RoleView, status_code=201)
def create_role(
    payload: RoleInput, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    return save_role(db, actor, payload)


@router.put("/roles/{role_id}", response_model=RoleView)
def update_role(
    role_id: int,
    payload: RoleInput,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    return save_role(db, actor, payload, role_id)


@router.delete("/roles/{role_id}", status_code=204)
def remove_role(
    role_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    delete_role(db, actor, role_id)


@router.get("/people/{person_id}/roles", response_model=PersonAccessView)
def person_roles(
    person_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return get_person_access(db, person_id)


@router.put("/people/{person_id}/roles", response_model=PersonAccessView)
def assign_roles(
    person_id: int,
    payload: RoleIdsInput,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    return set_person_roles(db, actor, person_id, payload.role_ids)


@router.get("/accounts/{user_id}/roles", response_model=StandaloneAccessView)
def account_roles(
    user_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    require_global(db, actor.person_id, "users.view", user_id=actor.user_id)
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return get_standalone_access(db, user_id)


@router.put("/accounts/{user_id}/roles", response_model=StandaloneAccessView)
def assign_account_roles(
    user_id: int,
    payload: RoleIdsInput,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    require_global(db, actor.person_id, "users.view", user_id=actor.user_id)
    return set_standalone_roles(db, actor, user_id, payload.role_ids)


@router.get("/group-roles")
def group_roles(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_group_admin(db, actor)
    linked = set(db.scalars(select(links().c.group_id)))
    assigned = {}
    for gid, rid in db.execute(
        select(GroupAccessRole.group_id, GroupAccessRole.role_id)
    ):
        assigned.setdefault(gid, []).append(rid)
    return [
        {
            "id": g.id,
            "name": g.name,
            "status": g.status,
            "linked": g.id in linked,
            "role_ids": assigned.get(g.id, []),
        }
        for g in db.scalars(select(Group).where(Group.automatic.is_(False)).order_by(Group.name, Group.id))
        if g.id not in linked or g.id in assigned
    ]


@router.put("/group-roles/{group_id}")
def update_group_roles(
    group_id: int,
    payload: RoleIdsInput,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    from src.app.access.service import assign_group_access

    return assign_group_access(db, actor, group_id, payload.role_ids)


class PolicyInput(BaseModel):
    revision: int = Field(ge=0)
    group_leaders: bool | None = None
    leader: list[int] = Field(max_length=100)
    member: list[int] = Field(max_length=100)


def policies(db):
    types = dict(BUILTIN_TYPES)
    departments = {
        d.ministry_key: d for d in db.scalars(select(Department)) if d.ministry_key
    }
    for key, d in departments.items():
        types.setdefault(key, d.custom_type_label or d.name)
    roles = {r.key: r.id for r in db.scalars(select(Role))}
    mappings = {r.ministry_key: r for r in db.scalars(select(MinistryPolicy))}
    rows = {}
    for key, title in types.items():
        d = departments.get(key)
        rows[key] = dict(
            key=key,
            label=title,
            ministry=d.name if d else None,
            active=bool(d and d.active),
            revision=mappings[key].revision if key in mappings else 0,
            group_leaders=mappings[key].group_leaders if key in mappings else None,
            suggested_group_leaders=key in DEFAULT_TEAMS,
            group_lead=[],
            team_role=roles.get(team_role(key)),
            leader=[roles["ministry-coordinator"]] if "ministry-coordinator" in roles else [],
            member=[],
            people=[],
            suggested_leader=[roles[k] for k in suggested(key)["leader"] if k in roles],
            suggested_member=[roles[k] for k in suggested(key)["member"] if k in roles],
        )
    for binding in db.scalars(select(MinistryBinding)):
        if binding.ministry_key in rows and binding.role_id != roles.get("ministry-coordinator"):
            rows[binding.ministry_key][binding.position].append(binding.role_id)
    a = affiliations()
    for key, position, pid, first, last in db.execute(
        select(
            a.c.ministry_key,
            a.c.position,
            a.c.person_id,
            Person.first_name,
            Person.last_name,
        )
        .join(Person, Person.id == a.c.person_id)
        .distinct()
    ):
        if key in rows:
            rows[key]["people"].append(
                dict(
                    id=pid,
                    name=" ".join(filter(None, [first, last])),
                    position=position,
                )
            )
    return rows


@router.get("/ministry-roles")
def ministry_policies(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_group_admin(db, actor)
    return list(policies(db).values())


@router.put("/ministry-roles/{key}")
def update_policy(
    key: str,
    payload: PolicyInput,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    lock_access_changes(db)
    require_group_admin(db, actor)
    previous = policies(db).get(key)
    if not previous:
        raise HTTPException(404, "Choose a ministry type")
    if previous["revision"] != payload.revision:
        raise HTTPException(
            409, "Ministry roles have changed. Reload and review them again."
        )
    ids = set(payload.leader + payload.member)
    if db.scalar(
        select(Role.id).where(Role.id.in_(ids), Role.key.in_(TEAM_ROLES)).limit(1)
    ):
        raise HTTPException(422, "Group leader access follows a group appointment")
    coordinator = db.scalar(select(Role.id).where(Role.key == "ministry-coordinator"))
    if coordinator in payload.member:
        raise HTTPException(422, "Appoint coordinators under Leadership")
    teams = (
        previous["group_leaders"]
        if payload.group_leaders is None
        else payload.group_leaders
    )
    if teams is False and any(
        p["position"] == "group_lead" for p in previous["people"]
    ):
        raise HTTPException(
            409,
            "Remove active group leaders under Leadership before disabling group leadership",
        )
    if teams and not previous["team_role"]:
        raise HTTPException(409, "Group leadership access has not been initialised")
    if ids != set(
        db.scalars(select(Role.id).where(Role.id.in_(ids), Role.key != "superadmin"))
    ):
        raise HTTPException(422, "Unknown role or Superadmin assignment")
    policy = db.get(MinistryPolicy, key)
    if not policy:
        policy = MinistryPolicy(ministry_key=key)
        db.add(policy)
    policy.group_leaders = teams
    policy.revision = payload.revision + 1
    db.flush()
    db.execute(delete(MinistryBinding).where(MinistryBinding.ministry_key == key))
    if teams:
        db.add(
            MinistryBinding(
                ministry_key=key, position="group_lead", role_id=previous["team_role"]
            )
        )
    for position in ("leader", "member"):
        db.add_all(
            [
                MinistryBinding(ministry_key=key, position=position, role_id=rid)
                for rid in set(getattr(payload, position)) - {coordinator}
            ]
        )
    AuditDAO(db).record(
        "ministry_access",
        0,
        "assign_roles",
        {
            "type": key,
            "before": {p: previous[p] for p in ("member", "leader", "group_leaders")},
            "after": payload.model_dump(),
            "affected": sorted({p["id"] for p in previous["people"]}),
        },
        actor_user_id=actor.user_id,
    )
    db.commit()
    return policies(db)[key]


def request_list(db, group_id, actor):
    from src.app.access.service import is_superadmin

    admin = is_superadmin(db, actor.person_id)
    if not admin and group_id not in (
        coordinator_groups(db, actor.person_id) | managed_groups(db, actor.person_id)
    ):
        raise HTTPException(403, "This group is outside your ministry")
    group = db.get(Group, group_id)
    if not group or group.status != "active":
        raise HTTPException(404, "Active group not found")
    if group.automatic:
        from src.app.groups.automatic import READ_ONLY
        raise HTTPException(409, READ_ONLY)
    roles = set(
        db.scalars(
            select(Role.name)
            .join(GroupAccessRole)
            .where(GroupAccessRole.group_id == group_id)
        )
    )
    from src.app.departments.models.database.models import DepartmentGroup

    departments = select(Department.ministry_key).where(
        Department.active.is_(True),
        (
            (Department.id == group.department_id)
            | Department.id.in_(
                select(DepartmentGroup.department_id).where(
                    DepartmentGroup.group_id == group_id
                )
            )
        ),
    )
    roles.update(
        db.scalars(
            select(Role.name)
            .join(MinistryBinding)
            .where(
                MinistryBinding.ministry_key.in_(departments),
                MinistryBinding.position == "member",
                Role.key != "ministry-member",
            )
        )
    )
    query = (
        select(MembershipRequest, Person)
        .join(Person)
        .where(
            MembershipRequest.group_id == group_id, MembershipRequest.state == "pending"
        )
    )
    if not admin:
        query = query.where(MembershipRequest.requested_by == actor.user_id)
    return dict(
        roles=sorted(roles),
        requests=[
            dict(
                id=row.id,
                name=" ".join(filter(None, [person.first_name, person.last_name])),
            )
            for row, person in db.execute(query)
        ],
    )


@router.get("/membership-requests/{group_id}")
def membership_requests(
    group_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    return request_list(db, group_id, actor)


@router.post("/membership-requests/{group_id}/people/{person_id}")
def request_member(
    group_id: int,
    person_id: int,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    lock_access_changes(db)
    if group_id not in (
        coordinator_groups(db, actor.person_id) | managed_groups(db, actor.person_id)
    ):
        raise HTTPException(403, "This group is outside your ministry")
    if not request_list(db, group_id, actor)["roles"]:
        raise HTTPException(409, "This membership does not need approval")
    if not db.scalar(
        select(Person.id).where(Person.id == person_id, Person.archived_at.is_(None))
    ):
        raise HTTPException(404, "Active person not found")
    if db.scalar(
        select(GroupMembership.id).where(
            GroupMembership.group_id == group_id,
            GroupMembership.person_id == person_id,
            GroupMembership.status == "active",
        )
    ):
        raise HTTPException(409, "Already a member")
    pending = db.scalar(
        select(MembershipRequest.id).where(
            MembershipRequest.group_id == group_id,
            MembershipRequest.person_id == person_id,
            MembershipRequest.state == "pending",
        )
    )
    if not pending:
        request = MembershipRequest(
            group_id=group_id, person_id=person_id, requested_by=actor.user_id
        )
        db.add(request)
        db.flush()
        for uid in db.scalars(
            select(User.id)
            .join(PersonRole, User.person_id == PersonRole.person_id)
            .join(Role, Role.id == PersonRole.role_id)
            .where(Role.key == "superadmin", User.enabled.is_(True))
        ):
            db.add(
                Notice(
                    user_id=uid,
                    section="ministries",
                    kind="membership_request",
                    target_type="membership_request",
                    target_id=request.id,
                )
            )
        db.commit()
    return request_list(db, group_id, actor)


class MembershipDecision(BaseModel):
    approve: bool
    roles: list[str]


@router.post("/membership-requests/{group_id}/{request_id}/decision")
def decide_member(
    group_id: int,
    request_id: int,
    payload: MembershipDecision,
    service: GroupService = Depends(GroupService),
    actor=Depends(get_current_user),
):
    db = service.group_dao.db
    lock_access_changes(db)
    require_group_admin(db, actor)
    request = db.get(MembershipRequest, request_id, with_for_update=True)
    if not request or request.group_id != group_id or request.state != "pending":
        raise HTTPException(409, "This request is no longer pending")
    requester = db.get(User, request.requested_by)
    person = db.get(Person, request.person_id)
    if payload.approve and (
        not requester
        or not requester.enabled
        or not person
        or person.archived_at
        or group_id not in coordinator_groups(db, requester.person_id)
        or request_list(db, group_id, actor)["roles"] != payload.roles
    ):
        raise HTTPException(
            409, "Request or roles changed. Review this membership again."
        )
    db.info["notification_actor"] = actor.user_id
    request.state = "approved" if payload.approve else "declined"
    AuditDAO(db).record(
        "membership_request",
        request_id,
        request.state,
        {"person": request.person_id, "group": group_id},
        actor_user_id=actor.user_id,
    )
    membership = service.group_dao.get_membership(group_id, request.person_id)
    if payload.approve and (not membership or membership.status != "active"):
        service.add_member(
            group_id, AddGroupMember(person_id=request.person_id, role_name="Member")
        )
    db.commit()
    return request_list(db, group_id, actor)


@router.get("/leadership/{department_id}")
def leadership(
    department_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    """A coordinator can see this panel without access to the ministry directory."""
    from src.app.access.leadership import enabled
    from src.app.access.ministry import ministry_ids
    from src.app.access.service import scopes_for, is_superadmin
    from src.app.groups.models.database.models import GroupRole

    def global_access(permission):
        return "global" in scopes_for(
            db, actor.person_id, permission, user_id=actor.user_id
        )

    if department_id not in ministry_ids(
        db, actor.person_id, "ministry.groups"
    ) and not global_access("departments.view"):
        raise HTTPException(403, "You cannot manage this ministry")
    dept = db.get(Department, department_id)
    if not dept:
        raise HTTPException(404, "Ministry not found")
    a = affiliations()
    coordinators = [
        dict(id=p.id, name=" ".join(filter(None, [p.first_name, p.last_name])))
        for p in db.scalars(
            select(Person)
            .join(a, Person.id == a.c.person_id)
            .where(a.c.department_id == department_id, a.c.position == "leader")
        )
    ]
    link = links()
    groups = {}
    delegated = coordinator_groups(db, actor.person_id)
    all_groups = global_access("groups.assign_leaders")
    protected = (
        set(db.scalars(select(GroupAccessRole.group_id)))
        if not is_superadmin(db, actor.person_id)
        else set()
    )
    for g in db.scalars(
        select(Group)
        .join(link, link.c.group_id == Group.id)
        .where(
            link.c.department_id == dept.id,
            Group.status == "active",
            Group.automatic.is_(False),
            Group.archived_at.is_(None),
        )
        .order_by(Group.name)
    ):
        groups[g.id] = dict(
            id=g.id,
            name=g.name,
            members=[],
            can_assign=bool(
                dept.active
                and g.id not in protected
                and (all_groups or g.id in delegated)
                and len(owners(db, g.id)) == 1
            ),
        )
    for gid, p, designation, active, is_leader in db.execute(
        select(
            GroupMembership.group_id,
            Person,
            GroupRole.designation,
            GroupRole.active,
            GroupRole.is_leader,
        )
        .select_from(GroupMembership)
        .join(GroupMembership.person)
        .outerjoin(GroupMembership.role)
        .where(
            GroupMembership.group_id.in_(groups.keys()),
            GroupMembership.status == "active",
            GroupMembership.date_left.is_(None),
            Person.archived_at.is_(None),
        )
        .order_by(Person.first_name, Person.last_name)
    ):
        groups[gid]["members"].append(
            dict(
                id=p.id,
                name=" ".join(filter(None, [p.first_name, p.last_name])),
                leader=bool(active and is_leader and designation == "main-leader"),
            )
        )
    return dict(
        id=dept.id,
        name=dept.name,
        coordinators=coordinators,
        groups=list(groups.values()),
        group_leaders=enabled(db, dept),
        study=dept.ministry_key == "bible-study",
    )


@router.get("/group-review")
def group_review(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    from src.app.groups.models.database.models import GroupRole
    from src.app.departments.models.database.models import AppRole, RoleAssignment

    require_group_admin(db, actor)
    admins = (
        select(Group.id, Group.name, Person, AppRole.name)
        .select_from(RoleAssignment)
        .join(RoleAssignment.person)
        .join(RoleAssignment.role)
        .join(Group, Group.id == RoleAssignment.group_id)
        .where(AppRole.kind == "group_administrator")
    )
    titles = (
        select(Group.id, Group.name, Person, GroupRole.name)
        .select_from(GroupMembership)
        .join(GroupMembership.group)
        .join(GroupMembership.person)
        .join(GroupMembership.role)
        .where(
            GroupMembership.status == "active",
            GroupRole.name != "Member",
            (
                GroupRole.designation.is_(None)
                | (GroupRole.designation != "main-leader")
            ),
        )
    )
    return [
        dict(
            group_id=gid,
            group=name,
            person_id=p.id,
            person=" ".join(filter(None, [p.first_name, p.last_name])),
            title=title,
            administrator=admin,
        )
        for admin, query in ((True, admins), (False, titles))
        for gid, name, p, title in db.execute(query)
    ]


class MoveMember(BaseModel):
    destination: int


@router.post("/move-member/{group_id}/{person_id}")
def move_member(
    group_id: int,
    person_id: int,
    payload: MoveMember,
    db: Session = Depends(get_db),
    actor=Depends(get_current_user),
):
    """Move ordinary members in one transaction, retaining their previous membership history."""
    from datetime import date

    from src.app.access.service import is_superadmin
    from src.app.groups.models.database.models import GroupRole

    lock_access_changes(db)
    db.info["notification_actor"] = actor.user_id
    dest = payload.destination
    admin = is_superadmin(db, actor.person_id)
    if not admin and not {dest, group_id}.issubset(
        coordinator_groups(db, actor.person_id)
    ):
        raise HTTPException(403, "Coordinate both groups to move a member")
    source = owners(db, group_id)
    if (
        len(source) != 1
        or not source[0].active
        or source != owners(db, dest)
        or dest == group_id
    ):
        raise HTTPException(409, "Choose another group in the same ministry")
    if (
        len(
            list(
                db.scalars(
                    select(Group.id).where(
                        Group.id.in_([group_id, dest]),
                        Group.automatic.is_(False),
                        Group.status == "active",
                        Group.archived_at.is_(None),
                    )
                )
            )
        )
        != 2
    ):
        raise HTTPException(409, "Both groups must be active")
    if db.scalar(
        select(GroupAccessRole.group_id)
        .where(GroupAccessRole.group_id.in_([group_id, dest]))
        .limit(1)
    ):
        raise HTTPException(
            409, "Review the direct group access before moving this person"
        )
    rows = {
        m.group_id: m
        for m in db.scalars(
            select(GroupMembership)
            .where(
                GroupMembership.person_id == person_id,
                GroupMembership.group_id.in_([group_id, dest]),
            )
            .with_for_update()
        )
    }
    old = rows.get(group_id)
    if (
        not old
        or old.status != "active"
        or old.date_left
        or (old.role and old.role.name != "Member")
    ):
        raise HTTPException(409, "Only current ordinary members may move")
    if dest in rows and rows[dest].status == "active":
        raise HTTPException(409, "Already in that group")
    today = date.today()
    old.status = "inactive"
    old.date_left = today
    if dest in rows:
        new = rows[dest]
        if new.date_left:
            GroupService._record_period(new, today)
    else:
        new = GroupMembership(group_id=dest, person_id=person_id, date_joined=today)
        db.add(new)
    new.role_id = db.scalar(
        select(GroupRole.id).where(
            GroupRole.name == "Member", GroupRole.is_leader.is_(False)
        )
    )
    new.status, new.date_left = "active", None
    AuditDAO(db).record(
        "group",
        group_id,
        "move_member",
        {"person_id": person_id, "destination": dest},
        actor_user_id=actor.user_id,
    )
    db.commit()
    return {"moved": True}
