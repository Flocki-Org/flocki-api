"""Authorization for occurrence-specific planning and bulk plan updates."""

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from src.app.rosters.leading import leads, can_assign
from src.app.access.service import scopes_for
from src.app.events.models.database.models import EventOccurrence, ServicePlanItem
from src.app.events.models.events import OccurrencePlanItemInput
from src.app.sermons.models import Sermon
from src.app.users.models.database.models import User


def forbid():
    raise HTTPException(status_code=403, detail="You do not have permission for this action")


def grant_scopes(db, actor, permission):
    user_id = actor.id if isinstance(actor, User) else getattr(actor, "user_id", None)
    return scopes_for(db, getattr(actor, "person_id", None), permission, user_id=user_id)


def has_global(db, actor, permission):
    return "global" in grant_scopes(db, actor, permission)


def require_permission(db, actor, permission):
    if not has_global(db, actor, permission):
        forbid()


def active_groups(db, actor):
    person_id = getattr(actor, "person_id", None)
    if not person_id:
        return set()
    from src.app.departments.organisation import group_ids
    return set(db.scalars(group_ids(person_id)))


def allows_plan(db, actor, plan, permission="services.view", groups=None):
    scopes = grant_scopes(db, actor, permission)
    if "global" in scopes:
        return True
    person_id = getattr(actor, "person_id", None)
    # Series templates are not assignments to every date. Only actual saved occurrences qualify.
    if not person_id or plan.occurrence.id is None:
        return False
    if scopes.intersection({"leading", "assigned"}) and plan.service_leader and plan.service_leader.id == person_id:
        if db.scalar(select(EventOccurrence.id).where(EventOccurrence.id == plan.occurrence.id, leads(person_id))):
            return True
    if "assigned" in scopes and plan.initialised and any(item.person_id == person_id for item in plan.items):
        return True
    if "team" in scopes:
        groups = active_groups(db, actor) if groups is None else groups
        # A draft preview of the roster is not a saved assignment or an access grant.
        return plan.worship_team_group_id in groups or (
            plan.initialised and any(item.assigned_group_id in groups for item in plan.items)
        )
    return False


def require_plan(db, actor, plan, permission="services.view"):
    if not allows_plan(db, actor, plan, permission):
        forbid()


def visible_occurrences(db, actor, rows, *, services_only=False):
    """Filter list rows without fetching every plan or treating templates as assignments."""
    scopes = grant_scopes(db, actor, "services.view")
    event_access = not services_only and has_global(db, actor, "events.view")
    person_id = getattr(actor, "person_id", None)
    assigned = bool(person_id and "assigned" in scopes)
    groups = active_groups(db, actor) if "team" in scopes else set()
    visible = set()
    ids = {row.id for row in rows if row.id is not None and row.event_type.has_order_of_service}
    if ids and "global" not in scopes:
        filters = []
        if person_id and scopes.intersection({"leading", "assigned"}):
            filters.append(leads(person_id))
        if groups:
            filters.append(EventOccurrence.worship_team_group_id.in_(groups))
        if filters:
            visible.update(db.scalars(select(EventOccurrence.id).where(EventOccurrence.id.in_(ids), or_(*filters))))
        item_filters = []
        if assigned:
            item_filters.extend([and_(Sermon.id.is_(None), ServicePlanItem.person_id == person_id), Sermon.preacher_id == person_id])
        if groups:
            item_filters.append(ServicePlanItem.assigned_group_id.in_(groups))
        if item_filters:
            visible.update(db.scalars(select(ServicePlanItem.occurrence_id)
                .join(EventOccurrence, EventOccurrence.id == ServicePlanItem.occurrence_id)
                .outerjoin(Sermon, Sermon.id == ServicePlanItem.sermon_id)
                .where(ServicePlanItem.occurrence_id.in_(ids), EventOccurrence.plan_initialised.is_(True),
                       or_(*item_filters)).distinct()))
    result = []
    for row in rows:
        service_access = row.event_type.has_order_of_service and ("global" in scopes or row.id in visible)
        if service_access:
            result.append(row)
        elif event_access:
            result.append(row.model_copy(update={"plan_state": None, "plan_item_count": 0}))
    return result


def visible_series_ids(db, actor):
    scopes = grant_scopes(db, actor, "services.view")
    person_id = getattr(actor, "person_id", None)
    matchers = [leads(person_id)] if person_id and scopes.intersection({"leading", "assigned"}) else []
    if person_id and "assigned" in scopes:
        matchers.extend([
            and_(EventOccurrence.plan_initialised.is_(True),
                 or_(and_(Sermon.id.is_(None), ServicePlanItem.person_id == person_id), Sermon.preacher_id == person_id)),
        ])
    groups = active_groups(db, actor) if "team" in scopes else set()
    if groups:
        matchers.extend([EventOccurrence.worship_team_group_id.in_(groups), and_(
            EventOccurrence.plan_initialised.is_(True), ServicePlanItem.assigned_group_id.in_(groups))])
    if not matchers:
        return set()
    return set(db.scalars(select(EventOccurrence.series_id)
        .outerjoin(ServicePlanItem, ServicePlanItem.occurrence_id == EventOccurrence.id)
        .outerjoin(Sermon, Sermon.id == ServicePlanItem.sermon_id).where(or_(*matchers)).distinct()))


def music_groups(db, actor, scopes):
    from src.app.access.leadership import managed_groups
    groups = active_groups(db, actor) if "team" in scopes or "global" in scopes else set()
    if "led_group" in scopes:
        groups |= managed_groups(db, actor.person_id, worship=True)
    return groups


def plan_capabilities(db, actor, plan):
    full = allows_plan(db, actor, plan, "services.edit")
    finalise = full and allows_plan(db, actor, plan, "services.finalise")
    can_edit = full and (plan.status == "draft" or finalise)
    scopes = grant_scopes(db, actor, "services.music_edit")
    groups = music_groups(db, actor, scopes)
    can_edit_songs = can_edit or (plan.status == "draft" and (
        "global" in scopes or plan.worship_team_group_id in groups
    ))
    from src.app.rosters.router import require_roster
    coverage = []
    for entry in plan.roster_coverage:
        try:
            require_roster(db, actor, entry.ministry_id)
            can_open = True
        except HTTPException:
            can_open = False
        coverage.append(entry.model_copy(update={
            "can_open_roster": can_open,
            "can_request": can_edit and not entry.requested and entry.state in ("unassigned", "cover"),
        }))
    return plan.model_copy(update={
        "roster_coverage": coverage,
        "can_edit": can_edit,
        "can_assign_leader": bool(plan.leading_ministry_id and can_assign(db, actor, plan.leading_ministry_id)),
        "worship_team_options": plan.worship_team_options if can_edit else [],
        "can_edit_songs": can_edit_songs,
        "can_finalise": finalise,
        "can_delete": allows_plan(db, actor, plan, "services.delete"),
        "editable_song_group_ids": sorted(groups) if can_edit_songs and not can_edit and "global" not in scopes else [],
    })


_TEXT_FIELDS = ("title", "song_key", "scripture_reference", "person_name", "notes", "leader_cue")


def frozen_item(item):
    """Only writable fields, with browser-compatible null normalization."""
    data = item.model_dump(include=set(OccurrencePlanItemInput.model_fields) - {"sermon_revision"})
    for field in _TEXT_FIELDS:
        data[field] = data[field] or None
    if data.get("person_id"):
        data["person_name"] = None
    response = data.get("assignment_response")
    if response:
        response["note"] = (response["note"] or "").strip() or None
    return data


def authorize_plan_write(db, actor, current, payload):
    """Run after the occurrence is locked; only award a scope from the same permission."""
    require_plan(db, actor, current)
    if allows_plan(db, actor, current, "services.edit"):
        if current.status == "final" or payload.status == "final":
            require_plan(db, actor, current, "services.finalise")
        return payload

    scopes = grant_scopes(db, actor, "services.music_edit")
    groups = music_groups(db, actor, scopes)
    team_id = current.worship_team_group_id
    if "global" not in scopes and team_id not in groups:
        forbid()
    if current.status != "draft" or payload.status != "draft":
        forbid()
    supplied = payload.model_fields_set
    if "worship_team_group_id" in supplied and payload.worship_team_group_id != team_id:
        forbid()
    if "service_theme" in supplied and (payload.service_theme or "").strip() != (current.service_theme or "").strip():
        forbid()

    def can_change(item):
        if item.item_type != "song":
            return False
        if "global" in scopes:
            return True
        effective = item.assigned_group_id
        if effective is None and not item.skip_worship_team_default:
            effective = team_id
        return effective in groups

    previous_protected = [i for i in current.items if not can_change(i)]
    submitted_protected = [i for i in payload.items if not can_change(i)]
    if list(map(frozen_item, previous_protected)) != list(map(frozen_item, submitted_protected)):
        forbid()
    # Music-only edits can change songs, but not their place in sections or simultaneous slots.
    def song_layout(rows):
        boundary = 0
        layout = []
        for item in rows:
            if not can_change(item):
                boundary += 1
            elif item.section_id or item.during_item_key or item.timing_key:
                layout.append((boundary, item.section_id, item.section_title, item.during_item_key, item.timing_key))
        return layout

    if song_layout(current.items) != song_layout(payload.items):
        forbid()
    # Use persisted versions of protected rows, not semantically similar client data.
    originals = iter(previous_protected)
    merged = [item if can_change(item) else OccurrencePlanItemInput.model_validate(
        next(originals).model_dump(include=set(OccurrencePlanItemInput.model_fields))) for item in payload.items]
    return payload.model_copy(update={"items": merged})
