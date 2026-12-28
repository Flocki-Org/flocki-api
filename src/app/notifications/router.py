from datetime import date, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from src.app.i18n import tr, date_label
from src.app.database import get_db
from src.app.events.models.database.models import EventOccurrence
from src.app.events.permissions import allows_plan, grant_scopes, visible_occurrences
from src.app.events.services.eventService import EventService, NoSeriesException, NoOccurrenceException, NoOrderOfServiceException
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.notifications.models import Notice, Subscription, Watch, now
from src.app.notifications.service import SECTIONS
from src.app.sermons.access import get_sermon_actor

router = APIRouter(prefix="/notifications", tags=["Notifications"])


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/subscriptions", dependencies=[Depends(private)])
def subscriptions(db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    subscribed = set(db.scalars(select(Subscription.section).where(Subscription.user_id == actor.id)))
    from src.app.domain_events.router import EMAIL_TOPICS
    muted = []
    for key in sorted(subscribed):
        if not key.startswith("mute:"):
            continue
        name = EMAIL_TOPICS.get(key[5:])
        if key.startswith("mute:group:"):
            group = db.get(Group, int(key.split(":")[-1]))
            name = group.name if group else "Former team"
        muted.append(dict(key=key, name=f"Email · {name}", description="Subscribe to remove this email exclusion.",
                          subscribed=False))
    return muted + [{"key": "email", "name": "Email notifications", "description": "Receive emails from matching church rules.",
             "subscribed": "email" in subscribed}] + [
        {"key": key, "name": title, "description": description, "subscribed": key in subscribed}
        for key, (title, description, permissions) in SECTIONS.items()
        if key in subscribed or any(grant_scopes(db, actor, permission) for permission in permissions)
    ]


def toggle(db, model, keys, enabled):
    if enabled:
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else postgres_insert
        db.execute(insert(model).values(**keys).on_conflict_do_nothing())
    else:
        item = db.get(model, tuple(keys.values()))
        if item:
            db.delete(item)
    db.commit()


@router.put("/subscriptions/{section}", dependencies=[Depends(private)])
def toggle_subscription(section: str, enabled: bool, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    if section.startswith("mute:") and enabled:
        toggle(db, Subscription, {"user_id": actor.id, "section": section}, False)
        return {"subscribed": True}
    if section != "email" and (section not in SECTIONS or (enabled and not any(
        grant_scopes(db, actor, permission) for permission in SECTIONS[section][2]
    ))):
        raise HTTPException(404, "Notification section not available")
    toggle(db, Subscription, {"user_id": actor.id, "section": section}, enabled)
    return {"subscribed": enabled}


def watch_access(db, actor, service, series_id, day):
    try:
        view = service.get_occurrence(series_id, day)
        permitted = bool(visible_occurrences(db, actor, [view]))
        if view.event_type.has_order_of_service:
            permitted = permitted or allows_plan(db, actor, service.get_plan(series_id, day))
    except (NoSeriesException, NoOccurrenceException, NoOrderOfServiceException):
        permitted = False
    if not permitted:
        raise HTTPException(404, "Event not found")
    return view


@router.get("/watches/{series_id}/{day}", dependencies=[Depends(private)])
def get_watch(series_id: int, day: date, service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    db = service.dao.db
    view = watch_access(db, actor, service, series_id, day)
    return {"watching": bool(view.id and db.get(Watch, (actor.id, view.id)))}


@router.put("/watches/{series_id}/{day}", dependencies=[Depends(private)])
def set_watch(series_id: int, day: date, enabled: bool, service: EventService = Depends(EventService),
              actor=Depends(get_sermon_actor)):
    db = service.dao.db
    view = watch_access(db, actor, service, series_id, day)
    occurrence_id = view.id
    if enabled and not occurrence_id:
        # Keep a stable ID across moves without changing or initialising its plan.
        insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else postgres_insert
        db.execute(insert(EventOccurrence).values(series_id=series_id, original_date=day, status="scheduled").on_conflict_do_nothing(
            index_elements=["series_id", "original_date"]
        ))
        occurrence_id = service.dao.get_occurrence(series_id, day).id
    if occurrence_id:
        toggle(db, Watch, {"user_id": actor.id, "occurrence_id": occurrence_id}, enabled)
    return {"watching": enabled}


def audiences(db, actor, service):
    from src.app.events.models.database.models import EventSeries, NamedServiceTemplate
    from src.app.groups.models.database.models import Group
    from src.app.people.models.database.models import Person, Household
    from src.app.departments.models.database.models import Department
    from src.app.worship.models.database.models import Song
    from src.app.sermons.models import Sermon
    from src.app.access.models import Role

    specs = {
        "song": (Song, "songs.view", "name", "worship"),
        "group": (Group, "groups.view", "name", "groups"),
        "ministry": (Department, "departments.view", "name", "ministries"),
        "person": (Person, "people.view", None, "people"),
        "household": (Household, "households.view", None, "households"),
        "template": (NamedServiceTemplate, "service_templates.view", "name", "services/templates"),
        "role": (Role, "roles.view", "name", "settings/access"),
    }
    permission_cache = {}
    target_cache = {}

    def scopes(permission):
        if permission not in permission_cache:
            permission_cache[permission] = grant_scopes(db, actor, permission)
        return permission_cache[permission]

    def resolve(notice):
        key = (notice.target_type, notice.target_id, notice.kind)
        if key not in target_cache:
            target_cache[key] = lookup(*key)
        return target_cache[key]

    def lookup(kind, id, action):
        if kind == "domain_delivery":
            from src.app.domain_events.dispatch import access_path
            from src.app.domain_events.models import Delivery
            delivery = db.get(Delivery, id)
            if (delivery and actor.enabled and delivery.status == "sent" and delivery.access_key
                    and delivery.target_kind == "person" and delivery.target_id == str(actor.id)):
                return None, access_path(delivery)
            return None
        if kind == "domain_access_request":
            from src.app.domain_events.access_requests import resolve_admin_request
            return resolve_admin_request(db, actor, id)
        if kind == "domain_event":
            from src.app.domain_events.dispatch import inbox_target
            from src.app.domain_events.models import DomainEvent
            published = db.get(DomainEvent, id)
            return inbox_target(db, actor, published, lookup) if published else None
        if kind == "membership_request":
            from src.app.access.models import MembershipRequest
            from src.app.access.service import is_superadmin
            request = db.get(MembershipRequest, id)
            if request and request.state == "pending" and is_superadmin(db, actor.person_id):
                return db.get(Group, request.group_id).name, f"/groups/{request.group_id}"
            return None
        if kind == "roster_coverage_request":
            from src.app.rosters.coverage_requests import resolve_notice
            return resolve_notice(db, actor, service, id)
        if kind in ("roster_decline", "roster_away"):
            from src.app.rosters.models import DutyAssignment
            from src.app.rosters.router import require_roster
            slot = db.get(DutyAssignment, id)
            if not slot or slot.state != "published":
                return None
            if kind == "roster_decline" and not any(r.response == "declined" for r in slot.replies):
                return None
            try:
                require_roster(db, actor, slot.department_id, write=True)
                if kind == "roster_away":
                    from src.app.rosters.lineups import absent_people
                    if not absent_people(db, slot, [r.person_id for r in slot.replies if r.response != "declined"]):
                        return None
                day = slot.duty_date or service.get_occurrence(slot.service_series_id, slot.service_original_date).date
            except (HTTPException, NoOccurrenceException, NoSeriesException):
                return None
            return f"{slot.label} · {date_label(day, '%d %b', 'd MMM')}", f"/ministries/{slot.department_id}/roster?start={day}"
        if kind == "leader_review":
            from src.app.rosters import leading
            from src.app.rosters.models import DutyAssignment
            from src.app.rosters.service import personal_response
            slot = db.get(DutyAssignment, id)
            if not slot or slot.state != "published" or not leading.can_assign(db, actor, slot.department_id):
                return None
            occ = service.dao.get_occurrence(slot.service_series_id, slot.service_original_date)
            if not occ or occ.status == "cancelled" or occ.service_leader_slot_id != slot.id:
                return None
            if personal_response(slot) != "declined" and slot.response != "withdrawn" and not occ.leader_review:
                return None
            day = occ.moved_to_date or occ.original_date
            return f"Service leader · {date_label(day, '%d %b', 'd MMM')}", f"/ministries/{slot.department_id}/roster?start={day}"
        if kind == "roster_release":
            from src.app.rosters.models import DutyAssignment as ReleasedDuty
            released = db.get(ReleasedDuty, id)
            if (released and released.person_id == actor.person_id and released.state == "cancelled"
                    and released.service_original_date):
                return f"{released.label} · {date_label(released.service_original_date, '%d %b', 'd MMM')}", "/my-assignments"
            return None
        if kind == "roster_duty":
            from src.app.rosters.replies import current, local_now
            from src.app.rosters.service import personal_response
            context = current(service, id, actor.person_id)
            if not context or personal_response(context[0], actor.person_id):
                return None
            slot, _, details = context
            offset = max(0, (details["date"] - local_now().date()).days // 30 * 30)
            return f"{slot.label} · {date_label(details['date'], '%d %b', 'd MMM')}", f"/my-assignments?offset={offset}"
        if kind == "flow_entry":
            from src.app.people_flows.service import resolve_entry
            return resolve_entry(db, actor, id)
        if kind in specs:
            model, permission, name, route = specs[kind]
            if "global" not in scopes(permission):
                return None
            row = db.get(model, id)
            if not row or getattr(row, "archived_at", None):
                return None
            return (getattr(row, name) if name else None, "/" + route + (f"/{id}" if kind != "role" else ""))
        if kind == "membership":
            if "global" not in scopes("groups.view"):
                return None
            row = db.get(GroupMembership, id)
            if row and row.person_id == actor.person_id and row.status == "active" and row.group.status == "active":
                return row.group.name, f"/groups/{row.group_id}"
            return None
        if kind == "sermon":
            grants = scopes("sermons.view")
            row = db.get(Sermon, id) if grants else None
            if row and ("global" in grants or ("own" in grants and actor.person_id and row.preacher_id == actor.person_id)):
                return row.title, f"/sermons/{id}"
            return None
        if kind == "series":
            row = db.get(EventSeries, id)
            if not row or row.archived_at:
                return None
            day = service.series_view(row).next_date or row.start_date
            try:
                view = service.get_occurrence(id, day)
            except (NoSeriesException, NoOccurrenceException):
                return None
        elif kind == "occurrence":
            row = db.get(EventOccurrence, id)
            if not row:
                return None
            try:
                view = service.get_occurrence(row.series_id, row.original_date)
            except (NoSeriesException, NoOccurrenceException):
                return None
        else:
            return None
        path = f"{view.series_id}/{view.original_date}"
        detail = f"{view.title} · {date_label(view.date, '%d %b %Y', 'medium')}"
        service_grants = scopes("services.view")
        if view.event_type.has_order_of_service and service_grants:
            if "global" in service_grants or allows_plan(db, actor, service.get_plan(view.series_id, view.original_date)):
                return detail, f"/services/{path}"
        if action not in {"service_final", "service_final_updated"} and "global" in scopes("events.view"):
            return detail, f"/events/{path}"
        return None

    return resolve


TITLES = {
    "membership_request": "Review ministry membership",
    "leader_review": "Review service leader",
    "roster_coverage_requested": "Roster coverage requested",
    "roster_away": "A volunteer is unavailable · review roster",
    "roster_decline": "A volunteer declined · review roster",
    "roster_released": "You’re no longer scheduled",
    "roster_assigned": "You’re on the roster",
    "domain_activity": "New Flocki notification", "domain_access_requested": "Access requested",
    "flow_entered": "Entered a People Flow step",
    "service_created": "New service", "service_final": "Service plan marked final",
    "service_final_updated": "Final service plan updated", "event_created": "New calendar event",
    "rescheduled": "Schedule changed", "cancelled": "Cancelled", "restored": "Back on the calendar",
    "song_created": "New song", "sermon_created": "New sermon", "group_created": "New group",
    "group_joined": "You were added to a group", "ministry_created": "New ministry",
    "person_created": "New person record", "household_created": "New household",
    "template_created": "New service template", "role_created": "New access role",
}


@router.get("", dependencies=[Depends(private)])
def inbox(before: int | None = Query(None, gt=0), limit: int = Query(20, ge=1, le=50),
          service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    db = service.dao.db
    resolve = audiences(db, actor, service)
    owner = Notice.user_id == actor.id
    items = []
    unread_count = 0
    cursor = None
    # Skip rows no longer visible, and never include them in the badge.
    # Only unread rows and the requested page need their targets resolved.
    query = select(Notice).where(owner, Notice.read_at.is_(None)).order_by(Notice.id.desc())
    for item in db.scalars(query).yield_per(100):
        if resolve(item):
            unread_count += 1
    query = select(Notice).where(owner).order_by(Notice.id.desc())
    if before:
        query = query.where(Notice.id < before)
    from src.app.domain_events.registry import CATALOG
    for item in db.scalars(query).yield_per(100):
        result = resolve(item)
        if not result:
            continue
        if len(items) == limit:
            cursor = items[-1]["id"]
            break
        label, link = result
        title = CATALOG[item.kind].label if item.kind in CATALOG else TITLES[item.kind]
        # Only format the requested page, not every unread notice counted above.
        from src.app.domain_events.content import details, recipient_details
        from src.app.domain_events.models import Delivery, DomainEvent
        event = None
        if item.kind == "domain_activity":
            delivery = db.get(Delivery, item.target_id)
            event = db.get(DomainEvent, delivery.event_id) if delivery else None
            if event and event.event_type in CATALOG:
                summary = recipient_details(db, actor.id, event)
                if summary is not None:
                    title = CATALOG[event.event_type].label
                    label = summary or label
        elif item.target_type == "domain_event":
            event = db.get(DomainEvent, item.target_id)
            if event and event.event_type in CATALOG:
                label = details(db, event) or label
        else:
            # A built-in subscription may have deduplicated the rule's inbox
            # delivery. Give those notices the same readable content.
            legacy = {"service_final_updated": "service_plan.finalized", "service_created": "calendar.event_created"}
            key = legacy.get(item.kind) or next((key for key, definition in CATALOG.items()
                if definition.legacy_kind == item.kind and definition.target_type == item.target_type), None)
            if key and CATALOG[key].target_type == item.target_type:
                label = details(db, type("Activity", (), {"event_type": key, "entity_id": item.target_id})()) or label
        items.append({"id": item.id, "section": ({"people_flows": "People Flows", "activity": "Activity"}[item.section]
                                            if item.section in {"people_flows", "activity"} else SECTIONS[item.section][0]), "title": tr(title),
                      "detail": label, "path": link, "created_at": item.created_at.replace(tzinfo=timezone.utc),
                      "read": item.read_at is not None})
    return {"items": items, "unread_count": unread_count, "next_before": cursor}


@router.post("/read-all", dependencies=[Depends(private)])
def read_all(service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    db = service.dao.db
    db.execute(update(Notice).where(Notice.user_id == actor.id, Notice.read_at.is_(None)).values(read_at=now()))
    db.commit()
    return {"ok": True}


@router.post("/{id}/read", dependencies=[Depends(private)])
def read_one(id: int, service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    db = service.dao.db
    db.execute(update(Notice).where(Notice.id == id, Notice.user_id == actor.id, Notice.read_at.is_(None)).values(read_at=now()))
    db.commit()
    return {"ok": True}
