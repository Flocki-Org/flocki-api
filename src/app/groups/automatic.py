"""Maintain a stable group identity. Its audience is always read from the source groups."""
from fastapi import HTTPException
from sqlalchemy import func, inspect, select

from src.app.departments.models.database.models import Department, DepartmentGroup
from src.app.departments.organisation import links
from src.app.groups.models.database.models import Group, GroupMembership

READ_ONLY = "Flocki manages this group automatically. Make changes in the ministry’s individual groups."


def reconcile(connection):
    """Run under the schema or membership transaction lock, also during upgrades."""
    link = links()
    sources = (select(link.c.department_id, func.count().label("total"))
               .join(Group, Group.id == link.c.group_id)
               .where(Group.automatic.is_(False), Group.status == "active", Group.archived_at.is_(None))
               .group_by(link.c.department_id).subquery())
    groups = Group.__table__
    ministries = Department.__table__
    query = (select(ministries.c.id, ministries.c.name, ministries.c.active, groups.c.id,
                    groups.c.name, groups.c.status)
             .outerjoin(sources, sources.c.department_id == ministries.c.id)
             .outerjoin(groups, (groups.c.department_id == ministries.c.id) & groups.c.automatic.is_(True))
             .where((sources.c.total >= 2) | groups.c.id.is_not(None)).order_by(ministries.c.id))
    rows = connection.execute(query).all()
    if not rows:
        return []
    # A manual group may already have the suggested name. Never adopt its ID or recipients.
    taken = {name.strip().casefold() for name in connection.scalars(
        select(groups.c.name).where(groups.c.automatic.is_(False)))}
    changed = []
    for mid, title, active, gid, name, status in rows:
        label = title.strip()
        if label.lower().endswith(" ministry"):
            label = label[:-9].rstrip()
        desired = f"All {label} Members"
        if desired.casefold() in taken:
            desired += " (Automatic)"
        if desired.casefold() in taken:
            desired += f" · {mid}"
        taken.add(desired.casefold())
        state = "active" if active else "inactive"
        if gid is None:
            connection.execute(groups.insert().values(
                department_id=mid, name=desired, status=state, automatic=True, rosterable=False))
        elif (name, status) != (desired, state):
            connection.execute(groups.update().where(groups.c.id == gid).values(name=desired, status=state))
            changed.append(gid)
    return changed


def before_flush(db):
    # All writers, including imports and transfers, share these invariants.
    touched = set()
    for obj in db.new | db.dirty | db.deleted:
        if isinstance(obj, (GroupMembership, DepartmentGroup)):
            touched.add(obj.group_id)
            target = inspect(obj).dict.get("group")
            if target is not None:
                touched.add(target.id)
        if isinstance(obj, Group):
            if obj.automatic or inspect(obj).attrs.automatic.history.deleted:
                if obj in db.deleted and any(isinstance(d, Department) and d.id == obj.department_id
                                            for d in db.deleted):
                    continue
                if obj in db.deleted or db.is_modified(obj, include_collections=False):
                    raise HTTPException(409, READ_ONLY)
            if obj in db.new or obj in db.deleted or db.is_modified(obj, include_collections=False):
                db.info["sync_combined_groups"] = True
        elif isinstance(obj, DepartmentGroup) or isinstance(obj, Department) and obj in db.dirty:
            db.info["sync_combined_groups"] = True
    touched.discard(None)
    if touched and db.scalar(select(Group.id).where(Group.automatic.is_(True), Group.id.in_(touched))):
        raise HTTPException(409, READ_ONLY)


def after_flush(db):
    if db.info.pop("sync_combined_groups", False):
        for gid in reconcile(db.connection()):
            group = db.identity_map.get(db.identity_key(Group, gid))
            if group is not None:
                db.expire(group)
