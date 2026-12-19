"""Authority follows current appointments. Never copy coordinator assignments into groups."""

from fastapi import HTTPException
from sqlalchemy import select

from src.app.access.models import MinistryPolicy, MinistryBinding, RoleGrant
from src.app.departments.models.database.models import Department
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.departments.organisation import links, main_leaders, standalone_leaders, owners

DEFAULT_TEAMS = {
    "worship",
    "hospitality",
    "bible-study",
    "ushers",
    "childrens-ministry",
    "youth",
}
TEAM_ROLES = {"group-leader", "bible-study-leader", "worship-leader"}


def team_role(key):
    return {"worship": "worship-leader", "bible-study": "bible-study-leader"}.get(
        key, "group-leader"
    )


def enabled(db, department):
    policy = (
        db.get(MinistryPolicy, department.ministry_key)
        if department.ministry_key
        else None
    )
    if policy and policy.group_leaders is not None:
        return policy.group_leaders
    return department.ministry_key in DEFAULT_TEAMS


def managed_groups(db, pid, *, worship=False):
    if not pid:
        return set()
    link = links()
    lead = main_leaders().subquery()
    # In ambiguous legacy groups no new administrative authority is inferred.
    other = link.alias()
    configured = (
        select(lead.c.group_id)
        .select_from(lead)
        .join(link, lead.c.group_id == link.c.group_id)
        .join(Department, link.c.department_id == Department.id)
        .join(MinistryPolicy, MinistryPolicy.ministry_key == Department.ministry_key)
        .join(MinistryBinding, MinistryBinding.ministry_key == Department.ministry_key)
        .join(RoleGrant, RoleGrant.role_id == MinistryBinding.role_id)
        .where(
            lead.c.person_id == pid,
            RoleGrant.scope == "led_group",
            Department.active.is_(True),
            MinistryPolicy.group_leaders.is_(True),
            MinistryBinding.position == "group_lead",
            ~select(other.c.group_id)
            .where(
                other.c.group_id == link.c.group_id,
                other.c.department_id != link.c.department_id,
            )
            .exists(),
        )
    )
    if worship:
        return set(
            db.scalars(
                configured.where(
                    Department.ministry_key == "worship", RoleGrant.permission == "services.music_edit"
                )
            )
        )
    return set(
        db.scalars(
            configured.where(RoleGrant.permission == "groups.members").union(
                standalone_leaders()
                .with_only_columns(GroupMembership.group_id)
                .where(GroupMembership.person_id == pid)
            )
        )
    )


def assert_enabled(db, gid):
    group = db.get(Group, gid)
    ministries = owners(db, gid)
    if not group or group.status != "active" or len(ministries) > 1:
        raise HTTPException(409, "Review this group's status and ministry links first")
    if ministries and (not ministries[0].active or not enabled(db, ministries[0])):
        raise HTTPException(409, "Group leaders are disabled for this ministry")
