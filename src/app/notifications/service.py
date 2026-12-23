"""Store pointers, not names, notes or personal data; resolve only with current grants."""
import hashlib
import json

from sqlalchemy import event, literal, select, union

from src.app.notifications.models import Notice, Subscription, Watch, now
from src.app.users.models.database.models import User

SECTIONS = {
    "services": ("Services", "New services and service templates.", ("services.view", "service_templates.view")),
    "worship": ("Worship", "New songs in the library.", ("songs.view",)),
    "sermons": ("Sermons", "New sermons you can view.", ("sermons.view",)),
    "calendar": ("Calendar", "New events and schedule changes.", ("events.view",)),
    "groups": ("Groups", "New groups and when you’re added to a group.", ("groups.view",)),
    "ministries": ("Ministries", "New ministries.", ("departments.view",)),
    "people": ("People", "New People and household records. No contact details are included.", ("people.view", "households.view")),
    "access": ("Users & Access", "New roles.", ("roles.view",)),
}

CREATES = {
    "event_series": ("calendar", "event_created", "series"),
    "songs": ("worship", "song_created", "song"),
    "sermons": ("sermons", "sermon_created", "sermon"),
    "groups": ("groups", "group_created", "group"),
    "group_memberships": ("groups", "group_joined", "membership"),
    "ministries": ("ministries", "ministry_created", "ministry"),
    "people": ("people", "person_created", "person"),
    "households": ("people", "household_created", "household"),
    "named_service_templates": ("services", "template_created", "template"),
    "access_roles": ("access", "role_created", "role"),
}


def emit(db, actor_id, section, kind, target_type, target_id, *, watched_only=False, person_id=None):
    if not actor_id or not target_id:
        return
    subscribers = select(Subscription.user_id).where(Subscription.section == section)
    if kind == "service_created":
        subscribers = select(Subscription.user_id).where(Subscription.section.in_(("services", "calendar")))
    if person_id is not None:
        subscribers = subscribers.join(User, User.id == Subscription.user_id).where(User.person_id == person_id)
    if target_type == "occurrence":
        watches = select(Watch.user_id).where(Watch.occurrence_id == target_id)
        subscribers = watches if watched_only else union(subscribers, watches)
    ids = subscribers.subquery()
    recipients = select(ids.c.user_id).distinct().join(User, User.id == ids.c.user_id).where(
        User.enabled.is_(True), ids.c.user_id != actor_id
    )
    table = Notice.__table__
    db.execute(table.insert().from_select(
        ["user_id", "section", "kind", "target_type", "target_id", "created_at"],
        recipients.add_columns(literal(section), literal(kind), literal(target_type), literal(target_id), literal(now())),
    ))


def install(session_class):
    @event.listens_for(session_class, "after_flush")
    def capture_creates(db, _context):
        actor = db.info.get("notification_actor")
        endpoint = db.info.get("notification_endpoint")
        if not actor or not endpoint or endpoint in {"import_elvanto", "upload_songs", "add_people_from_spreadsheet"}:
            return
        for row in db.new:
            table = getattr(row, "__tablename__", None)
            if table not in CREATES:
                continue
            if table == "event_series" and endpoint not in {"create_event", "duplicate_series", "duplicate_occurrence"}:
                continue
            if table == "sermons" and endpoint != "create":
                continue  # Draft plan sync must never send a new-sermon alert.
            if table == "group_memberships" and row.status != "active":
                continue
            section, kind, target = CREATES[table]
            if table == "event_series":
                from src.app.events.models.database.models import EventType
                event_type = db.get(EventType, row.event_type_id)
                if event_type and event_type.has_order_of_service:
                    section, kind = "services", "service_created"
            emit(db, actor, section, kind, target, row.id,
                 person_id=row.person_id if table == "group_memberships" else None)


def final_digest(plan):
    data = {
        "theme": plan.service_theme,
        "team": plan.worship_team_group_id,
        "items": [
            item.model_dump(mode="json", include={
                "item_type", "title", "song_id", "song_key", "scripture_reference", "person_id", "person_name",
                "duration_minutes", "notes", "leader_cue", "assigned_group_id", "skip_worship_team_default",
                "skip_leader_default",
                "sermon_id", "sermon_revision",
            }) | {field: getattr(item, field) for field in
                  ("section_id", "section_title", "timing_key", "during_item_key") if getattr(item, field)}
            for item in plan.items
        ],
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def final_notice(db, occurrence, previous_digest, plan):
    digest = final_digest(plan)
    occurrence.notification_final_digest = digest
    if digest != previous_digest:
        from src.app.slack import capture
        capture(db, "plan", occurrence.id, 600 if previous_digest else 0, digest=digest)
        emit(db, db.info.get("notification_actor"), "services",
             "service_final_updated" if previous_digest else "service_final",
             "occurrence", occurrence.id, watched_only=True)


def schedule_key(view):
    return (view.date, view.start_time, view.end_time, view.all_day)


def schedule_notice(db, occurrence, kind):
    if occurrence.id:
        emit(db, db.info.get("notification_actor"), "calendar", kind, "occurrence", occurrence.id)


def schedule_snapshot(service, series, start=None):
    """Include materialised dates that can be watched and one visible calendar anchor."""
    db = service.dao.db
    if not db.info.get("notification_actor"):
        return {}
    rows = service.dao.occurrences_for_series(series.id, from_date=start)
    if not rows:
        from datetime import date
        anchor = service._view_on_or_after(series, start or max(date.today(), series.start_date))
        row = service._materialise(series, anchor.original_date, commit=False)
        db.flush()
        rows = [row]
    return {row.id: schedule_key(service._single_view(series, row.original_date, row)) for row in rows}


def schedule_changes(service, series, before):
    db = service.dao.db
    for row in service.dao.occurrences_for_series(series.id):
        if row.id not in before or row in db.deleted:
            continue
        view = service._single_view(series, row.original_date, row)
        if schedule_key(view) != before[row.id]:
            schedule_notice(db, row, "rescheduled")
