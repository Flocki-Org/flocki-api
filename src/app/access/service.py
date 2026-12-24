from uuid import uuid4

from fastapi import HTTPException
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import event, inspect, and_, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.departments.organisation import owners, standalone_leaders, functions, memberships
from src.app.access.catalog import CATALOGUE, STARTER_ROLES
from src.app.access.ministry import explained, ministry_roles, require_context
from src.app.access.models import MinistryBinding, GroupAccessRole, AccountRole, PersonRole, Role, RoleGrant
from src.app.audit.daos.auditDAO import AuditDAO
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User

SUPERADMIN = "superadmin"
BOOTSTRAP_EMAIL = "admin@flocki.org"


class Grant(BaseModel):
    permission: str
    scope: str = "global"


class RoleView(BaseModel):
    id: int
    key: str
    name: str
    description: str
    system: bool
    grants: list[Grant]


class RoleInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    description: str = Field(default="", max_length=500)
    grants: list[Grant] = Field(default_factory=list, max_length=200)

    @field_validator("name", "description", mode="before")
    @classmethod
    def strip(cls, val):
        return val.strip() if isinstance(val, str) else val

    @model_validator(mode="after")
    def validate_catalogue(self):
        keys = set()
        for item in self.grants:
            entry = CATALOGUE.get(item.permission)
            if not entry or item.scope not in entry["scopes"]:
                raise ValueError("Unknown permission or unsupported scope")
            key = (item.permission, item.scope)
            if key in keys:
                raise ValueError("Duplicate permission and scope")
            keys.add(key)
        return self


class RoleIdsInput(BaseModel):
    role_ids: list[int] = Field(max_length=100)

    @field_validator("role_ids")
    @classmethod
    def valid_ids(cls, ids):
        if any(role_id <= 0 for role_id in ids) or len(set(ids)) != len(ids):
            raise ValueError("Role IDs must be unique positive integers")
        return ids


class PersonAccessView(BaseModel):
    responsibilities: list[dict] = Field(default_factory=list)
    ministry_sources: list[dict] = Field(default_factory=list)
    person_id: int
    role_ids: list[int]
    roles: list[RoleView]
    effective_permissions: list[Grant]


def get_role_view(role: Role) -> RoleView:
    return RoleView(id=role.id, key=role.key, name=role.name, description=role.description, system=role.system,
                    grants=[Grant(permission=g.permission, scope=g.scope)
                            for g in sorted(role.grants, key=lambda g: (g.permission, g.scope))])


def _person_roles(db, person_id):
    if person_id is None:
        return []
    return list(db.scalars(select(Role).join(PersonRole, PersonRole.role_id == Role.id)
                           .where(PersonRole.person_id == person_id).order_by(Role.name_key)))


def inherited_roles():
    active = memberships().subquery()
    return (select(active.c.person_id, GroupAccessRole.role_id)
            .select_from(active)
            .join(GroupAccessRole, GroupAccessRole.group_id == active.c.group_id)
            .join(Role, Role.id == GroupAccessRole.role_id).where(Role.key != SUPERADMIN))


def effective_roles():
    standalone = standalone_leaders().subquery()
    leaders = select(standalone.c.person_id, Role.id).select_from(standalone).join(Role, Role.key == "group-leader")
    return select(PersonRole.person_id, PersonRole.role_id).union(inherited_roles(), ministry_roles(), leaders).subquery()


def _effective(db, person_id):
    assignments = effective_roles()
    return list(db.scalars(select(Role).join(assignments, assignments.c.role_id == Role.id)
                           .where(assignments.c.person_id == person_id).order_by(Role.name_key)))


def _account_roles(db, user_id):
    if user_id is None:
        return []
    return list(db.scalars(select(Role).join(AccountRole, AccountRole.role_id == Role.id)
                           .join(User, User.id == AccountRole.user_id)
                           .where(User.id == user_id, User.person_id.is_(None), Role.key != SUPERADMIN)
                           .order_by(Role.name_key)))


def load_roles(db: Session, person_id: int | None, *, user_id: int | None = None) -> list[RoleView]:
    roles = _effective(db, person_id) if person_id is not None else _account_roles(db, user_id)
    return [get_role_view(role) for role in roles]


def _aggregate(roles):
    if any(role.key == SUPERADMIN for role in roles):
        return [Grant(permission=key) for key in sorted(CATALOGUE)]
    pairs = {(g.permission, g.scope) for role in roles for g in role.grants}
    # Only recognized catalogue entries participate, even if the catalogue evolves.
    return [Grant(permission=key, scope=scope) for key, scope in sorted(pairs)
            if scope in CATALOGUE.get(key, {}).get("scopes", ())]


def load_grants(db: Session, person_id: int | None, *, user_id: int | None = None) -> list[Grant]:
    if person_id is not None:
        return _aggregate(_effective(db, person_id))
    return [grant for grant in _aggregate(_account_roles(db, user_id)) if grant.scope == "global"]


def is_superadmin(db: Session, person_id: int | None) -> bool:
    return any(role.key == SUPERADMIN for role in _person_roles(db, person_id))


def scopes_for(db: Session, person_id: int | None, permission: str, *, user_id: int | None = None) -> set[str]:
    allowed = CATALOGUE.get(permission, {}).get("scopes", ())
    if not allowed:
        return set()
    if person_id is None:
        if user_id is None or "global" not in allowed:
            return set()
        entry = db.scalar(select(AccountRole.role_id)
            .join(User, User.id == AccountRole.user_id)
            .join(Role, Role.id == AccountRole.role_id)
            .join(RoleGrant, RoleGrant.role_id == Role.id)
            .where(User.id == user_id, User.person_id.is_(None), Role.key != SUPERADMIN,
                   RoleGrant.permission == permission, RoleGrant.scope == "global").limit(1))
        return {"global"} if entry is not None else set()
    assignments = effective_roles()
    rows = db.execute(select(Role.key, RoleGrant.scope).join(assignments, assignments.c.role_id == Role.id)
                      .outerjoin(RoleGrant, and_(RoleGrant.role_id == Role.id, RoleGrant.permission == permission))
                      .where(assignments.c.person_id == person_id,
                             or_(Role.key == SUPERADMIN, RoleGrant.scope.in_(allowed)))).all()
    if any(key == SUPERADMIN for key, _ in rows):
        return {"global"}
    return {scope for _, scope in rows}


def require_global(db: Session, person_id: int | None, permission: str, *, user_id: int | None = None):
    if "global" not in scopes_for(db, person_id, permission, user_id=user_id):
        raise HTTPException(403, "You do not have permission to do this")


def lock_access_changes(db: Session) -> None:
    # A transaction-level lock shared by grant changes, account deactivation and
    # identity linkage. Unlike a process lock, it also serializes separate workers.
    if db.get_bind().dialect.name == "postgresql":
        db.execute(text("SELECT pg_advisory_xact_lock(43018547261180276)"))


def _active_superadmins(db):
    return list(db.scalars(select(User.id).join(Person, Person.id == User.person_id)
                           .join(PersonRole, PersonRole.person_id == User.person_id)
                           .join(Role, Role.id == PersonRole.role_id)
                           .where(Role.key == SUPERADMIN, User.enabled.is_(True), User.password.is_not(None), User.password != "", Person.archived_at.is_(None))))


def protect_last_superadmin(db: Session, user: User):
    # Call with the transaction lock held, before changing the user.
    ids = _active_superadmins(db)
    if user.id in ids and len(ids) <= 1:
        raise HTTPException(409, "Keep at least one active Superadmin")


def protect_last_superadmin_person(db: Session, person_id: int):
    user = db.scalar(select(User).where(User.person_id == person_id))
    if user is not None:
        protect_last_superadmin(db, user)


def bootstrap_superadmin(db: Session, user_id: int | None = None, commit: bool = True):
    """Register fixed roles and bootstrap the one legacy admin exactly once."""
    lock_access_changes(db)
    admin = None
    for key, (name, description, grants) in STARTER_ROLES.items():
        # Select one role at a time and reconcile managed grants as defaults evolve.
        role = db.scalar(select(Role).where(Role.key == key))
        if role is None:
            # A locally created office role keeps its name, assignments and grants.
            # Allocate a distinct display name for the built-in designation.
            if key in {"group-leader", "bible-study-leader", "worship-leader", "elder", "deacon", "ministry-member", "ministry-coordinator", "service-planner", "rostered-service-leader"}:
                suffix = 1
                while db.scalar(select(Role.id).where(Role.name_key == name.casefold())) is not None:
                    suffix += 1
                    name = f"{STARTER_ROLES[key][0]} (office {suffix})"
            role = Role(key=key, name=name, name_key=name.casefold(), description=description, system=True)
            db.add(role)
        if key == SUPERADMIN:
            admin = role
        current = {(g.permission, g.scope): g for g in role.grants}
        wanted = set(grants)
        for pair in current.keys() - wanted:
            role.grants.remove(current[pair])
        role.grants.extend(RoleGrant(permission=p, scope=s) for p, s in sorted(wanted - current.keys()))
    db.flush()
    # Once a Superadmin person role exists, startup never re-grants to an email.
    if admin.bootstrap_complete:
        if not _active_superadmins(db):
            raise RuntimeError("RBAC cannot start without an active Superadmin")
        if commit:
            db.commit()
        return
    if user_id is None:
        user = db.scalar(select(User).where(User.email == BOOTSTRAP_EMAIL))
    else:
        user = db.get(User, user_id)
    if not user or not user.enabled or not user.password:
        raise RuntimeError("Verify the existing active Flocki administrator before enabling RBAC")
    if user.person_id is None:
        person = Person(first_name=user.first_name or "Flocki", last_name=user.last_name or "Administrator")
        db.add(person)
        db.flush()
        user.person_id = person.id
    elif db.get(Person, user.person_id).archived_at is not None:
        raise RuntimeError("The Flocki administrator must be linked to an active person")
    db.add(PersonRole(person_id=user.person_id, role_id=admin.id))
    admin.bootstrap_complete = True
    AuditDAO(db).record("person_access", user.person_id, "bootstrap_superadmin",
                        {"role_ids": [admin.id]}, actor_user_id=user.id)
    if commit:
        db.commit()


def _has_ceiling(db, actor_person_id, grants, *, actor_user_id=None):
    owned = {}
    for g in load_grants(db, actor_person_id, user_id=actor_user_id):
        owned.setdefault(g.permission, set()).add(g.scope)
    for g in grants:
        have = owned.get(g.permission, set())
        if g.scope not in have and "global" not in have:
            raise HTTPException(403, "You may only manage grants already in your own access")


def require_can_manage_person(db, actor_person_id: int | None, target_person_id: int | None, *, actor_user_id=None):
    """Prevent delegated account administrators taking over a higher-privilege profile."""
    if target_person_id is None:
        return
    if is_superadmin(db, target_person_id) and not is_superadmin(db, actor_person_id):
        raise HTTPException(403, "Only a Superadmin can manage a Superadmin account")
    _has_ceiling(db, actor_person_id, load_grants(db, target_person_id), actor_user_id=actor_user_id)


def get_person_access(db, person_id) -> PersonAccessView:
    if db.get(Person, person_id) is None:
        raise HTTPException(404, "Person not found")
    roles = _effective(db, person_id)
    from src.app.groups.models.database.models import Group, GroupMembership
    details = explained(db, person_id)
    active = memberships().subquery()
    for gid, name, rid in db.execute(select(Group.id, Group.name, GroupAccessRole.role_id)
            .join(GroupAccessRole, GroupAccessRole.group_id == Group.id)
            .join(active, active.c.group_id == Group.id)
            .where(active.c.person_id == person_id)):
        details.append(dict(group_id=gid, group_name=name, role_id=rid, position="group"))
    lead_role = next((r.id for r in roles if r.key == "group-leader"), None)
    if lead_role:
        for gid, name in db.execute(select(Group.id, Group.name).where(Group.id.in_(
                standalone_leaders().with_only_columns(GroupMembership.group_id).where(GroupMembership.person_id == person_id)))):
            details.append(dict(group_id=gid, group_name=name, role_id=lead_role, position="group_lead"))
    return PersonAccessView(person_id=person_id, responsibilities=functions(db, person_id), ministry_sources=details, role_ids=[r.id for r in _person_roles(db, person_id)],
                            roles=[get_role_view(r) for r in roles], effective_permissions=_aggregate(roles))


def _commit(db):
    try:
        db.commit()
    except IntegrityError as e:
        db.rollback()
        raise HTTPException(409, "Access changed or that role name already exists") from e


def _require_custom_role(db, role_id):
    role = db.get(Role, role_id)
    if role is None:
        raise HTTPException(404, "Role not found")
    if role.system:
        raise HTTPException(409, "Built-in roles are protected; copy one to customise it")
    return role


def save_role(db, actor, payload: RoleInput, role_id=None) -> RoleView:
    lock_access_changes(db)
    require_global(db, actor.person_id, "roles.edit" if role_id else "roles.create", user_id=actor.user_id)
    _has_ceiling(db, actor.person_id, payload.grants, actor_user_id=actor.user_id)
    if any(g.scope == "led_group" for g in payload.grants):
        raise HTTPException(422, "Group leadership permissions are managed through Ministry access")
    if role_id:
        role = _require_custom_role(db, role_id)
        _has_ceiling(db, actor.person_id, role.grants, actor_user_id=actor.user_id)
        if db.scalar(select(MinistryBinding.role_id).where(MinistryBinding.role_id == role_id).limit(1)):
            require_group_admin(db, actor)
        if any(g.scope == "ministry" for g in payload.grants):
            if any(db.scalar(select(t.role_id).where(t.role_id == role_id).limit(1))
                   for t in (PersonRole, AccountRole, GroupAccessRole)):
                raise HTTPException(409, "Remove non-ministry assignments first")
        audit_action = "update"
        previous = {(g.permission, g.scope) for g in role.grants}
    else:
        role = Role(key=f"custom-{uuid4().hex}", system=False)
        db.add(role)
        audit_action = "create"
        previous = set()
    role.name, role.name_key, role.description = payload.name, payload.name.casefold(), payload.description
    if db.scalar(select(Role.id).where(Role.name_key == role.name_key, Role.id != (role.id or -1))
                 .execution_options(autoflush=False)) is not None:
        raise HTTPException(409, "That role name already exists")
    wanted = {(g.permission, g.scope) for g in payload.grants}
    for g in list(role.grants):
        if (g.permission, g.scope) not in wanted:
            role.grants.remove(g)
    role.grants.extend(RoleGrant(permission=p, scope=s) for p, s in sorted(wanted - previous))
    db.flush()
    AuditDAO(db).record("access_role", role.id, audit_action,
                        {"grants_before": sorted(previous), "grants_after": sorted(wanted)}, actor_user_id=actor.user_id)
    view = get_role_view(role)
    _commit(db)
    return view


def delete_role(db, actor, role_id):
    lock_access_changes(db)
    require_global(db, actor.person_id, "roles.delete", user_id=actor.user_id)
    role = _require_custom_role(db, role_id)
    _has_ceiling(db, actor.person_id, role.grants, actor_user_id=actor.user_id)
    if db.scalar(select(MinistryBinding.role_id).where(MinistryBinding.role_id == role_id).limit(1)):
        raise HTTPException(409, "Remove this role from ministry mappings first")
    if (db.scalar(select(GroupAccessRole.group_id).where(GroupAccessRole.role_id == role_id).limit(1)) is not None
            or db.scalar(select(PersonRole.person_id).where(PersonRole.role_id == role_id).limit(1)) is not None
            or db.scalar(select(AccountRole.user_id).where(AccountRole.role_id == role_id).limit(1)) is not None):
        raise HTTPException(409, "Remove this role from people and accounts before deleting it")
    AuditDAO(db).record("access_role", role_id, "delete", actor_user_id=actor.user_id)
    db.delete(role)
    _commit(db)


def set_person_roles(db, actor, person_id, ids) -> PersonAccessView:
    lock_access_changes(db)
    require_context(db, ids)
    require_global(db, actor.person_id, "roles.assign", user_id=actor.user_id)
    require_can_manage_person(db, actor.person_id, person_id, actor_user_id=actor.user_id)
    person = db.get(Person, person_id)
    if person is None:
        raise HTTPException(404, "Person not found")
    before = {r.id: r for r in _person_roles(db, person_id)}
    after = {r.id: r for r in db.scalars(select(Role).where(Role.id.in_(ids)))}
    if set(after) != set(ids):
        raise HTTPException(422, "Unknown role")
    superadmin_actor = is_superadmin(db, actor.person_id)
    removed, added = before.keys() - after.keys(), after.keys() - before.keys()
    for role in [*(before[i] for i in removed), *(after[i] for i in added)]:
        if role.key in {"elder", "deacon"} and not superadmin_actor:
            raise HTTPException(403, "Only a Superadmin may change Elder or Deacon permissions")
        if role.key == SUPERADMIN and not superadmin_actor:
            raise HTTPException(403, "Only a Superadmin may change Superadmin grants")
        _has_ceiling(db, actor.person_id, role.grants, actor_user_id=actor.user_id)
    if any(before[i].key == SUPERADMIN for i in removed):
        protect_last_superadmin_person(db, person_id)
    if any(after[i].key == SUPERADMIN for i in added):
        user = db.scalar(select(User).where(User.person_id == person_id, User.enabled.is_(True), User.password.is_not(None), User.password != ""))
        if not user or person.archived_at is not None:
            raise HTTPException(409, "Superadmin requires an active person and linked account")
    for role_id in removed:
        db.delete(db.get(PersonRole, (person_id, role_id)))
    for role_id in added:
        db.add(PersonRole(person_id=person_id, role_id=role_id))
    if removed or added:
        AuditDAO(db).record("person_access", person_id, "assign_roles",
                            {"role_ids_before": sorted(before), "role_ids_after": sorted(after)}, actor_user_id=actor.user_id)
    _commit(db)
    return get_person_access(db, person_id)


class StandaloneAccessView(BaseModel):
    user_id: int
    role_ids: list[int]
    roles: list[RoleView]
    effective_permissions: list[Grant]


def _standalone_user(db, user_id: int) -> User:
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(404, "Account not found")
    if user.person_id is not None:
        raise HTTPException(409, "Manage this linked account’s roles under People & access.")
    return user


def get_standalone_access(db, user_id: int) -> StandaloneAccessView:
    _standalone_user(db, user_id)
    roles = load_roles(db, None, user_id=user_id)
    return StandaloneAccessView(user_id=user_id, role_ids=[role.id for role in roles], roles=roles,
                                effective_permissions=load_grants(db, None, user_id=user_id))


def set_standalone_roles(db, actor, user_id: int, ids: list[int]) -> StandaloneAccessView:
    lock_access_changes(db)
    require_context(db, ids)
    require_global(db, actor.person_id, "roles.assign", user_id=actor.user_id)
    user = _standalone_user(db, user_id)
    _has_ceiling(db, actor.person_id, load_grants(db, None, user_id=user.id), actor_user_id=actor.user_id)
    roles = list(db.scalars(select(Role).where(Role.id.in_(ids))))
    if len(roles) != len(ids):
        raise HTTPException(422, "Unknown role")
    protected = {"elder", "deacon"}
    current_offices = {r.id for r in _account_roles(db, user_id) if r.key in protected}
    if current_offices != {r.id for r in roles if r.key in protected} and not is_superadmin(db, actor.person_id):
        raise HTTPException(403, "Only a Superadmin may change Elder or Deacon permissions")
    if any(role.key == SUPERADMIN for role in roles):
        raise HTTPException(409, "Superadmin requires a linked People record.")
    if any(not any(g.scope == "global" for g in role.grants) for role in roles):
        raise HTTPException(422, "Roles without church-wide permissions require a linked People record.")
    _has_ceiling(db, actor.person_id, (g for g in _aggregate(roles) if g.scope == "global"),
                 actor_user_id=actor.user_id)
    before = {role.id for role in _account_roles(db, user_id)}
    after = set(ids)
    for role_id in before - after:
        db.delete(db.get(AccountRole, (user_id, role_id)))
    for role_id in after - before:
        db.add(AccountRole(user_id=user_id, role_id=role_id))
    if before != after:
        AuditDAO(db).record("access_account", user_id, "assign_account_roles",
                            {"role_ids_before": sorted(before), "role_ids_after": sorted(after)}, actor_user_id=actor.user_id)
    _commit(db)
    return get_standalone_access(db, user_id)


def require_group_admin(db, actor):
    if not is_superadmin(db, actor.person_id):
        raise HTTPException(403, "Only a Superadmin can manage group access roles")


def assign_group_access(db, actor, group_id, ids):
    from src.app.groups.models.database.models import Group
    lock_access_changes(db)
    require_context(db, ids)
    require_group_admin(db, actor)
    group = db.get(Group, group_id)
    if not group:
        raise HTTPException(404, "Group not found")
    before = set(db.scalars(select(GroupAccessRole.role_id).where(GroupAccessRole.group_id == group_id)))
    after = set(ids)
    if after - before and owners(db, group_id):
        raise HTTPException(409, "Configure inherited access under Ministry access. Existing group grants can only be removed.")
    if after - before and group.status != "active":
        raise HTTPException(409, "Restore the group before assigning roles")
    if after != set(db.scalars(select(Role.id).where(Role.id.in_(after), Role.key != SUPERADMIN))):
        raise HTTPException(422, "Unknown role or Superadmin assignment")
    for rid in before - after:
        db.delete(db.get(GroupAccessRole, (group_id, rid)))
    for rid in after - before:
        db.add(GroupAccessRole(group_id=group_id, role_id=rid))
    if before != after:
        AuditDAO(db).record("group_access", group_id, "assign_roles",
                            {"role_ids_before": sorted(before), "role_ids_after": sorted(after)},
                            actor_user_id=actor.user_id)
    _commit(db)
    return {"role_ids": sorted(after)}


@event.listens_for(Session, "before_flush")
def protect_access_membership(db, context, instances):
    # Also cover changes through ministries, imports and other ORM writers.
    from src.app.groups.models.database.models import Group, GroupMembership
    groups = set()
    for obj in db.new | db.dirty | db.deleted:
        if isinstance(obj, GroupMembership):
            groups.add(obj.group_id)
            groups.update(inspect(obj).attrs.group_id.history.deleted)
        elif isinstance(obj, Group) and (obj in db.deleted or inspect(obj).attrs.status.history.has_changes()):
            groups.add(obj.id)
    groups.discard(None)
    if not groups:
        return
    lock_access_changes(db)
    if db.scalar(select(GroupAccessRole.group_id).where(GroupAccessRole.group_id.in_(groups)).limit(1)) is None:
        return
    uid = db.info.get("notification_actor")
    actor = db.get(User, uid) if uid else None
    if not actor or not actor.enabled or not is_superadmin(db, actor.person_id):
        raise HTTPException(403, "Only a Superadmin can change membership or status of a group granting access")


@event.listens_for(Session, "before_flush")
def protect_ministry_roles(db, context, instances):
    from src.app.access.ministry import guard_changes
    guard_changes(db)
    from src.app.groups.automatic import before_flush
    before_flush(db)


@event.listens_for(Session, "after_flush_postexec")
def check_ministry_roles(db, context):
    from src.app.access.ministry import verify_changes
    verify_changes(db)
    from src.app.groups.automatic import after_flush
    after_flush(db)
    db.info.pop("approved_leadership", None)
    if db.info.pop("check_leader_duties", False):
        from src.app.rosters.leading import withdraw_ineligible
        withdraw_ineligible(db)
        from src.app.rosters.lineups import withdraw_departures
        withdraw_departures(db)


@event.listens_for(Session, "after_rollback")
def clear_ministry_check(db):
    db.info.pop("sync_combined_groups", None)
    db.info.pop("approved_leadership", None)
    db.info.pop("ministry_before", None)
    db.info.pop("check_leader_duties", None)
