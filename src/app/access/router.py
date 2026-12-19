from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from src.app.access.catalog import CATALOGUE
from src.app.access.ministry import affiliations, coordinator_groups, suggested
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
    return [get_role_view(role) for role in db.scalars(select(Role).order_by(Role.system.desc(), Role.name_key))]


@router.post("/roles", response_model=RoleView, status_code=201)
def create_role(payload: RoleInput, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    return save_role(db, actor, payload)


@router.put("/roles/{role_id}", response_model=RoleView)
def update_role(role_id: int, payload: RoleInput, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    return save_role(db, actor, payload, role_id)


@router.delete("/roles/{role_id}", status_code=204)
def remove_role(role_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    delete_role(db, actor, role_id)


@router.get("/people/{person_id}/roles", response_model=PersonAccessView)
def person_roles(person_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return get_person_access(db, person_id)


@router.put("/people/{person_id}/roles", response_model=PersonAccessView)
def assign_roles(
    person_id: int, payload: RoleIdsInput, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    return set_person_roles(db, actor, person_id, payload.role_ids)


@router.get("/accounts/{user_id}/roles", response_model=StandaloneAccessView)
def account_roles(user_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_global(db, actor.person_id, "users.view", user_id=actor.user_id)
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return get_standalone_access(db, user_id)


@router.put("/accounts/{user_id}/roles", response_model=StandaloneAccessView)
def assign_account_roles(
    user_id: int, payload: RoleIdsInput, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    require_global(db, actor.person_id, "users.view", user_id=actor.user_id)
    return set_standalone_roles(db, actor, user_id, payload.role_ids)


@router.get("/group-roles")
def group_roles(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_group_admin(db, actor)
    assigned = {}
    for gid, rid in db.execute(select(GroupAccessRole.group_id, GroupAccessRole.role_id)):
        assigned.setdefault(gid, []).append(rid)
    return [
        {"id": g.id, "name": g.name, "status": g.status, "role_ids": assigned.get(g.id, [])}
        for g in db.scalars(select(Group).order_by(Group.name, Group.id))
    ]


@router.put("/group-roles/{group_id}")
def update_group_roles(
    group_id: int, payload: RoleIdsInput, db: Session = Depends(get_db), actor=Depends(get_current_user)
):
    from src.app.access.service import assign_group_access

    return assign_group_access(db, actor, group_id, payload.role_ids)


class PolicyInput(BaseModel):
    revision: int = Field(ge=0)
    leader: list[int] = Field(max_length=100)
    member: list[int] = Field(max_length=100)


def policies(db):
    types = dict(BUILTIN_TYPES)
    departments = {d.ministry_key: d for d in db.scalars(select(Department)) if d.ministry_key}
    for key, d in departments.items():
        types.setdefault(key, d.custom_type_label or d.name)
    roles = {r.key: r.id for r in db.scalars(select(Role))}
    revisions = dict(db.execute(select(MinistryPolicy.ministry_key, MinistryPolicy.revision)).all())
    rows = {}
    for key, title in types.items():
        d = departments.get(key)
        rows[key] = dict(
            key=key,
            label=title,
            ministry=d.name if d else None,
            active=bool(d and d.active),
            revision=revisions.get(key, 0),
            leader=[],
            member=[],
            people=[],
            suggested_leader=[roles[k] for k in suggested(key)["leader"] if k in roles],
            suggested_member=[roles[k] for k in suggested(key)["member"] if k in roles],
        )
    for binding in db.scalars(select(MinistryBinding)):
        if binding.ministry_key in rows:
            rows[binding.ministry_key][binding.position].append(binding.role_id)
    a = affiliations()
    for key, position, pid, first, last in db.execute(
        select(a.c.ministry_key, a.c.position, a.c.person_id, Person.first_name, Person.last_name)
        .join(Person, Person.id == a.c.person_id)
        .distinct()
    ):
        if key in rows:
            rows[key]["people"].append(dict(id=pid, name=" ".join(filter(None, [first, last])), position=position))
    return rows


@router.get("/ministry-roles")
def ministry_policies(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_group_admin(db, actor)
    return list(policies(db).values())


@router.put("/ministry-roles/{key}")
def update_policy(key: str, payload: PolicyInput, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    lock_access_changes(db)
    require_group_admin(db, actor)
    previous = policies(db).get(key)
    if not previous:
        raise HTTPException(404, "Choose a ministry type")
    if previous["revision"] != payload.revision:
        raise HTTPException(409, "Ministry roles have changed. Reload and review them again.")
    ids = set(payload.leader + payload.member)
    if ids != set(db.scalars(select(Role.id).where(Role.id.in_(ids), Role.key != "superadmin"))):
        raise HTTPException(422, "Unknown role or Superadmin assignment")
    policy = db.get(MinistryPolicy, key)
    if not policy:
        policy = MinistryPolicy(ministry_key=key)
        db.add(policy)
    policy.revision = payload.revision + 1
    db.flush()
    db.execute(delete(MinistryBinding).where(MinistryBinding.ministry_key == key))
    for position in ("leader", "member"):
        db.add_all(
            [
                MinistryBinding(ministry_key=key, position=position, role_id=rid)
                for rid in set(getattr(payload, position))
            ]
        )
    AuditDAO(db).record(
        "ministry_access",
        0,
        "assign_roles",
        {
            "type": key,
            "before": {p: previous[p] for p in ("member", "leader")},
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
    if not admin and group_id not in coordinator_groups(db, actor.person_id):
        raise HTTPException(403, "This group is outside your ministry")
    group = db.get(Group, group_id)
    if not group or group.status != "active":
        raise HTTPException(404, "Active group not found")
    roles = set(db.scalars(select(Role.name).join(GroupAccessRole).where(GroupAccessRole.group_id == group_id)))
    from src.app.departments.models.database.models import DepartmentGroup

    departments = select(Department.ministry_key).where(
        Department.active.is_(True),
        (
            (Department.id == group.department_id)
            | Department.id.in_(select(DepartmentGroup.department_id).where(DepartmentGroup.group_id == group_id))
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
        .where(MembershipRequest.group_id == group_id, MembershipRequest.state == "pending")
    )
    if not admin:
        query = query.where(MembershipRequest.requested_by == actor.user_id)
    return dict(
        roles=sorted(roles),
        requests=[
            dict(id=row.id, name=" ".join(filter(None, [person.first_name, person.last_name])))
            for row, person in db.execute(query)
        ],
    )


@router.get("/membership-requests/{group_id}")
def membership_requests(group_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    return request_list(db, group_id, actor)


@router.post("/membership-requests/{group_id}/people/{person_id}")
def request_member(group_id: int, person_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    lock_access_changes(db)
    if group_id not in coordinator_groups(db, actor.person_id):
        raise HTTPException(403, "This group is outside your ministry")
    if not request_list(db, group_id, actor)["roles"]:
        raise HTTPException(409, "This membership does not need approval")
    if not db.scalar(select(Person.id).where(Person.id == person_id, Person.archived_at.is_(None))):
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
        request = MembershipRequest(group_id=group_id, person_id=person_id, requested_by=actor.user_id)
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
        raise HTTPException(409, "Request or roles changed. Review this membership again.")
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
        service.add_member(group_id, AddGroupMember(person_id=request.person_id, role_name="Member"))
    db.commit()
    return request_list(db, group_id, actor)
