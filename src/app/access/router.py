from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.access.catalog import CATALOGUE
from src.app.access.models import Role
from src.app.access.service import (
    PersonAccessView, RoleIdsInput, RoleInput, RoleView, StandaloneAccessView, delete_role, get_person_access,
    get_role_view, get_standalone_access, require_global, save_role, set_person_roles, set_standalone_roles,
)
from src.app.database import get_db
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
def assign_roles(person_id: int, payload: RoleIdsInput, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    return set_person_roles(db, actor, person_id, payload.role_ids)


@router.get("/accounts/{user_id}/roles", response_model=StandaloneAccessView)
def account_roles(user_id: int, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_global(db, actor.person_id, "users.view", user_id=actor.user_id)
    require_global(db, actor.person_id, "roles.view", user_id=actor.user_id)
    return get_standalone_access(db, user_id)


@router.put("/accounts/{user_id}/roles", response_model=StandaloneAccessView)
def assign_account_roles(user_id: int, payload: RoleIdsInput, db: Session = Depends(get_db), actor=Depends(get_current_user)):
    require_global(db, actor.person_id, "users.view", user_id=actor.user_id)
    return set_standalone_roles(db, actor, user_id, payload.role_ids)


@router.get("/group-roles")
def group_roles(db: Session = Depends(get_db), actor=Depends(get_current_user)):
    from src.app.access.service import require_group_admin, GroupAccessRole
    from src.app.groups.models.database.models import Group
    require_group_admin(db, actor)
    assigned = {}
    for gid, rid in db.execute(select(GroupAccessRole.group_id, GroupAccessRole.role_id)):
        assigned.setdefault(gid, []).append(rid)
    return [{"id": g.id, "name": g.name, "status": g.status, "role_ids": assigned.get(g.id, [])}
            for g in db.scalars(select(Group).order_by(Group.name, Group.id))]


@router.put("/group-roles/{group_id}")
def update_group_roles(group_id: int, payload: RoleIdsInput, db: Session = Depends(get_db),
                       actor=Depends(get_current_user)):
    from src.app.access.service import assign_group_access
    return assign_group_access(db, actor, group_id, payload.role_ids)
