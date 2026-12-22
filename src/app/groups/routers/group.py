from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi_pagination import Page, Params
from sqlalchemy import select

from src.app.access.leadership import assert_enabled, managed_groups, enabled
from src.app.access.ministry import coordinator_groups
from src.app.departments.ministry_types import BIBLE_STUDY
from src.app.groups.services.groupService import (
    AddGroupMember,
    CreateGroup,
    DuplicateMembershipException,
    GroupCategoryInput,
    GroupCategoryUpdate,
    GroupCategoryView,
    GroupInUseException,
    GroupMemberView,
    GroupService,
    GroupView,
    NoGroupException,
    NoGroupRoleException,
    UpdateGroup,
    UpdateGroupMember,
)
from src.app.people.services.addressService import NoAddressException
from src.app.people.services.peopleService import NoPersonException
from src.app.users.models.user import User
from src.app.users.routers.login import get_current_user

from src.app.access.group_scope import administered_groups, study_groups
from src.app.access.service import require_global, scopes_for
from src.app.departments.models.database.models import Department
from src.app.venues.models import Venue


def _check_home_venue_links(db, actor, venue_ids):
    if not venue_ids or "global" in scopes_for(db, actor.person_id, "addresses.view", user_id=actor.user_id):
        return
    private = db.scalar(select(Venue.id).where(Venue.id.in_(venue_ids), Venue.address_source == "person").limit(1))
    if private is not None:
        raise HTTPException(403, "Address access required to approve a home venue")


def can_assign_leaders(service, actor, group_id):
    db = service.group_dao.db
    if "global" in scopes_for(db, actor.person_id, "groups.assign_leaders", user_id=actor.user_id):
        return True
    return group_id in administered_groups(db, actor.person_id) or group_id in coordinator_groups(db, actor.person_id)


def check_membership_change(service, actor, group_id, person_id, payload=None):
    from src.app.access.service import lock_access_changes
    db = service.group_dao.db
    lock_access_changes(db)
    old = service.group_dao.get_membership(group_id, person_id)
    role_id = getattr(payload, "role_id", None)
    role_name = getattr(payload, "role_name", None)
    role = service.group_dao.get_role(role_id) if role_id else service.group_dao.get_role_by_name(role_name or "Member")
    if role_name and role_name not in {"Leader", "Member"}:
        raise HTTPException(422, "Choose Leader or Member")
    if role_id and (not role or not role.active or (role.designation != "main-leader" and role.name != "Member")):
        raise HTTPException(422, "Choose Leader or Member")
    leadership = (old and old.role and old.role.is_leader) or (role and role.is_leader) or role_name == "Leader"
    if leadership:
        if not can_assign_leaders(service, actor, group_id):
            raise HTTPException(403, "Group leader assignment permission required")
        if role_name == "Leader" or (role_id and role.designation == "main-leader"):
            assert_enabled(db, group_id)
        db.info["approved_leadership"] = {group_id}
    elif group_id not in (coordinator_groups(db, actor.person_id) | managed_groups(db, actor.person_id)):
        require_global(service.group_dao.db, actor.person_id, "groups.edit", user_id=actor.user_id)


router = APIRouter(tags=["Groups"])


@router.get("/groups/categories", response_model=List[GroupCategoryView])
def list_group_categories(include_inactive: bool = False, service: GroupService = Depends(GroupService),
                          current_user: User = Depends(get_current_user)):
    return service.list_categories(include_inactive)


@router.post("/groups/categories", status_code=status.HTTP_201_CREATED, response_model=GroupCategoryView)
def create_group_category(payload: GroupCategoryInput, service: GroupService = Depends(GroupService),
                          current_user: User = Depends(get_current_user)):
    try:
        return service.create_category(payload)
    except GroupInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.put("/groups/categories/{category_id}", response_model=GroupCategoryView)
def update_group_category(category_id: int, payload: GroupCategoryUpdate, service: GroupService = Depends(GroupService),
                          current_user: User = Depends(get_current_user)):
    try:
        return service.update_category(category_id, payload)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/groups/categories/{category_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group_category(category_id: int, service: GroupService = Depends(GroupService),
                          current_user: User = Depends(get_current_user)):
    try:
        service.delete_category(category_id)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except GroupInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/groups", response_model=Page[GroupView])
def list_groups(page: int = 1, page_size: int = 10, name: Optional[str] = None, category_id: Optional[int] = None,
                group_status: Optional[str] = Query(None, alias="status"), include_members: bool = False,
                department_id: Optional[int] = None, unassigned: bool = False,
                service: GroupService = Depends(GroupService), current_user: User = Depends(get_current_user)):
    db = service.group_dao.db
    allowed = None
    if "global" not in scopes_for(db, current_user.person_id, "groups.view", user_id=current_user.user_id):
        allowed = study_groups(db, current_user.person_id) | administered_groups(db, current_user.person_id) | coordinator_groups(db, current_user.person_id) | managed_groups(db, current_user.person_id)
    return service.search(
        Params(page=page, size=page_size), name, category_id, group_status, include_members,
        department_id=department_id, unassigned=unassigned, allowed_ids=allowed,
    )


@router.post("/groups", status_code=status.HTTP_201_CREATED, response_model=GroupView)
def create_group(payload: CreateGroup, service: GroupService = Depends(GroupService),
                 current_user: User = Depends(get_current_user)):
    try:
        if payload.leader_person_id and not can_assign_leaders(service, current_user, None):
            raise HTTPException(403, "Group leader assignment permission required")
        if payload.leader_person_id and payload.department_id:
            db = service.group_dao.db
            ministry = db.get(Department, payload.department_id)
            if not ministry or not ministry.active or not enabled(db, ministry):
                raise HTTPException(409, "Group leaders are disabled for this ministry")
        _check_home_venue_links(service.group_dao.db, current_user, payload.venue_ids)
        return service.create(payload)
    except (NoGroupException, NoPersonException, NoAddressException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/groups/{group_id}", response_model=GroupView)
def get_group(group_id: int, include_members: bool = False, service: GroupService = Depends(GroupService),
              current_user: User = Depends(get_current_user)):
    try:
        view = service.get(group_id, include_members=include_members)
        if include_members:
            from src.app.departments.organisation import links, owners
            from src.app.departments.organisation import affiliations
            from src.app.access.service import is_superadmin
            from src.app.groups.models.database.models import Group
            from src.app.people.models.database.models import Person
            from src.app.groups.services.groupService import MinistryRef
            db = service.group_dao.db
            ministries = owners(db, group_id)
            view.linked = bool(ministries)
            if len(ministries) == 1:
                ministry = ministries[0]
                view.ministry = MinistryRef(id=ministry.id, name=ministry.name)
                a = affiliations()
                view.coordinators = [" ".join(filter(None, [p.first_name, p.last_name])) for p in
                    db.scalars(select(Person).join(a, Person.id == a.c.person_id)
                               .where(a.c.department_id == ministry.id, a.c.position == "leader"))]
                if is_superadmin(db, current_user.person_id) or group_id in coordinator_groups(db, current_user.person_id):
                    link = links()
                    view.destinations = [dict(id=g.id, name=g.name) for g in db.scalars(
                        select(Group).join(link, link.c.group_id==Group.id).where(
                            link.c.department_id == ministry.id, Group.status == "active", Group.automatic.is_(False), Group.id != group_id))]
        if not include_members:
            view.leaders = service.leaders(group_id)
        return view
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put("/groups/{group_id}", response_model=GroupView)
@router.patch("/groups/{group_id}", response_model=GroupView)
def update_group(group_id: int, payload: UpdateGroup, service: GroupService = Depends(GroupService),
                 current_user: User = Depends(get_current_user)):
    try:
        if payload.department_id:
            ministry = service.group_dao.db.get(Department, payload.department_id)
            if ministry and ministry.ministry_key == BIBLE_STUDY and service._require_group(group_id).department_id != ministry.id:
                require_global(service.group_dao.db, current_user.person_id, "groups.assign_leaders", user_id=current_user.user_id)
        if "venue_ids" in payload.model_fields_set:
            existing = {venue.id for venue in service._require_group(group_id).venues}
            _check_home_venue_links(service.group_dao.db, current_user, set(payload.venue_ids) - existing)
        return service.update(group_id, payload)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except NoAddressException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/groups/{group_id}/archive", response_model=GroupView)
def archive_group(group_id: int, service: GroupService = Depends(GroupService),
                  current_user: User = Depends(get_current_user)):
    try:
        return service.archive(group_id)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/groups/{group_id}/restore", response_model=GroupView)
def restore_group(group_id: int, service: GroupService = Depends(GroupService),
                  current_user: User = Depends(get_current_user)):
    try:
        return service.restore(group_id)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/groups/{group_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_group(group_id: int, force: bool = False, service: GroupService = Depends(GroupService),
                 current_user: User = Depends(get_current_user)):
    try:
        service.delete(group_id, force=force)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except GroupInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/groups/{group_id}/members", response_model=List[GroupMemberView])
def list_members(group_id: int, include_inactive: bool = False, service: GroupService = Depends(GroupService),
                 current_user: User = Depends(get_current_user)):
    try:
        return service.members(group_id, include_inactive)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/groups/{group_id}/leaders", response_model=List[GroupMemberView])
def list_leaders(group_id: int, service: GroupService = Depends(GroupService),
                 current_user: User = Depends(get_current_user)):
    try:
        return service.leaders(group_id)
    except NoGroupException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/groups/{group_id}/members", status_code=status.HTTP_201_CREATED, response_model=GroupMemberView)
def add_member(group_id: int, payload: AddGroupMember, service: GroupService = Depends(GroupService),
               current_user: User = Depends(get_current_user)):
    try:
        check_membership_change(service, current_user, group_id, payload.person_id, payload)
        return service.add_member(group_id, payload)
    except DuplicateMembershipException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except (NoGroupException, NoPersonException, NoGroupRoleException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put("/groups/{group_id}/members/{person_id}", response_model=GroupMemberView)
def update_member(group_id: int, person_id: int, payload: UpdateGroupMember,
                  service: GroupService = Depends(GroupService), current_user: User = Depends(get_current_user)):
    try:
        check_membership_change(service, current_user, group_id, person_id, payload)
        return service.update_member(group_id, person_id, payload)
    except (NoPersonException, NoGroupRoleException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/groups/{group_id}/members/{person_id}", response_model=GroupMemberView)
def remove_member(group_id: int, person_id: int, service: GroupService = Depends(GroupService),
                  current_user: User = Depends(get_current_user)):
    try:
        check_membership_change(service, current_user, group_id, person_id)
        return service.remove_member(group_id, person_id)
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/groups/{group_id}/administrators/{person_id}", response_model=GroupView)
def remove_group_administrator(group_id: int, person_id: int, service: GroupService = Depends(GroupService),
                               current_user: User = Depends(get_current_user)):
    try:
        service.remove_administrator(group_id, person_id)
        return service.get(group_id, include_members=True)
    except (NoGroupException, NoPersonException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/groups/{group_id}/administrators", deprecated=True)
def retired_administrator(group_id: int, current_user: User = Depends(get_current_user)):
    raise HTTPException(410, "Appoint a coordinator or a group leader under Leadership")
