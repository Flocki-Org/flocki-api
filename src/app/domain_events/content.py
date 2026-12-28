"""Bounded, tenant-local activity summaries shared by notification transports.

The envelope stays small. Resolve current source data at delivery time, never
serialize arbitrary models or expose private notes, addresses, or credentials.
A mapped shared chat is an approved destination, not proof of individual access.
Operational service/sermon details and public calendar summaries may also be
sent to a configured direct recipient without record access. Personal
activities and non-public calendar details require current record access.
"""
from src.app.i18n import tr, date_label as local_date
from src.app.domain_events.registry import CATALOG

GENERIC = "You have a new notification"
MAX_DETAIL = 2400


def clean(value, limit=300):
    if value is None:
        return ""
    value = " ".join(str(value).split())
    return value if len(value) <= limit else value[:limit - 1] + "…"


def bounded(lines, limit=MAX_DETAIL):
    result = []
    used = 0
    for line in filter(None, lines):
        if used + len(line) + 1 > limit - 32:
            result.append(tr("More details in Flocki."))
            break
        result.append(line)
        used += len(line) + 1
    return "\n".join(result)


def field(label, value, limit=300):
    value = clean(value, limit)
    return f"{tr(label)}: {value}" if value else ""


def name(db, person_id, fallback=None):
    from src.app.people.models.database.models import Person
    from src.app.sermons.service import display_name
    return display_name(db.get(Person, person_id) if person_id else None, fallback)


def date_label(day):
    return local_date(day, "%a, %d %b %Y", "medium") if day else ""


def schedule(day, start, end, all_day=False):
    times = tr("All day") if all_day else "–".join(t.strftime("%H:%M") for t in (start, end) if t)
    return " · ".join(filter(None, (date_label(day), times)))


def service_lines(db, occurrence):
    from src.app.events.daos.eventDAO import EventDAO
    from src.app.events.services.eventService import EventService

    series = occurrence.series
    if not series or series.archived_at or occurrence.status == "cancelled" or occurrence.plan_status != "final":
        return []
    # The read-only view uses canonical songs, sermons, service leader and
    # published rosters, instead of stale names on the original plan rows.
    plan = EventService(EventDAO(db))._plan_view(series, occurrence.original_date, occurrence)
    view = plan.occurrence
    lines = [field("Service", view.title), field("When", schedule(view.date, view.start_time, view.end_time, view.all_day)),
             field("Theme", plan.service_theme),
             field("Service leader", plan.service_leader.name if plan.service_leader else None),
             field("Worship team", plan.effective_worship_team_group_name)]
    # Keep sermon details near the top even if a long running order is clipped.
    for item in plan.items:
        if item.item_type == "sermon":
            lines.extend([field("Sermon", item.title), field("Passage", item.scripture_reference),
                          field("Preacher", item.person_display_name or item.person_name)])
    if plan.roster_duties:
        lines.append(tr("Ministry roster"))
        for duty in plan.roster_duties:
            lines.append(" · ".join(filter(None, (clean(duty.ministry, 100), clean(duty.label, 100),
                                                    clean(duty.person_name, 150)))))
    if plan.items:
        lines.append(tr("Running order"))
    last_section = None
    for item in plan.items:
        if item.section_title and item.section_title != last_section:
            lines.append(clean(item.section_title, 100))
        last_section = item.section_title
        title = clean(item.song_name or item.title or item.item_type.replace("_", " ").capitalize(), 200)
        parts = [item.planned_start.strftime("%H:%M") if item.planned_start else "", title,
                 clean(item.scripture_reference, 100), field("Key", item.song_key, 20),
                 clean(item.person_display_name or item.person_name or item.effective_group_name, 120)]
        lines.append(" · ".join(filter(None, parts)))
    return lines


def details(db, event, *, shared=False, shared_group_id=None):
    """Return allowlisted details; callers must authorize private recipients."""
    definition = CATALOG[event.event_type]
    kind = definition.target_type
    if shared and kind not in {"sermon", "occurrence", "series"}:
        return ""
    lines = []
    if kind == "sermon":
        from src.app.sermons.models import Sermon
        row = db.get(Sermon, event.entity_id)
        if row:
            lines = [field("Title", row.title), field("Passage", row.passage),
                     field("Preacher", name(db, row.preacher_id, row.preacher_name)),
                     field("Series", row.series.name if row.series else None)]
    elif kind == "occurrence":
        from src.app.events.models.database.models import EventOccurrence
        row = db.get(EventOccurrence, event.entity_id)
        if row:
            lines = service_lines(db, row)
    elif kind == "series":
        from src.app.events.models.database.models import EventSeries
        row = db.get(EventSeries, event.entity_id)
        if row and not row.archived_at and (not shared or row.website_public or (shared_group_id is not None and row.group_id == shared_group_id)):
            lines = [field("Event", row.title), field("When", schedule(row.start_date, row.start_time, row.end_time, row.all_day)),
                     field("Type", row.event_type.name if row.event_type else None),
                     field("Group", row.group.name if row.group else None),
                     field("Repeats", row.frequency)]
            if not shared:
                lines.append(field("Description", row.description, 800))
    elif kind == "person":
        from src.app.people.models.database.models import Person
        row = db.get(Person, event.entity_id)
        if row and not row.archived_at:
            lines = [field("Person", name(db, row.id)), field("Membership", row.membership_status)]
    elif kind == "ministry_task":
        from src.app.ministry_tasks.models import TaskCard, TaskColumn
        from src.app.departments.models.database.models import Department
        row = db.get(TaskCard, event.entity_id)
        if row:
            entered = db.get(TaskColumn, event.entered_column_id) if event.entered_column_id else None
            left = db.get(TaskColumn, event.left_column_id) if event.left_column_id else None
            column = db.get(TaskColumn, row.column_id)
            ministry = db.get(Department, row.ministry_id)
            lines = [field("Task", row.title), field("Ministry", ministry.name if ministry else None),
                     field("Left column", left.name if left else None),
                     field("Entered column", entered.name if entered else None),
                     field("Current column", column.name if column and column != entered else None),
                     field("Assigned to", name(db, row.assignee_person_id)),
                     field("Due", date_label(row.due_on)), field("Description", row.description, 800)]
    elif kind is None:
        from src.app.people_flows.models import Flow, Run, Step
        row = db.get(Run, event.entity_id)
        if row:
            flow = db.get(Flow, row.flow)
            entered = db.get(Step, event.entered_step_id) if event.entered_step_id else None
            completed = db.get(Step, event.completed_step_id) if event.completed_step_id else None
            current = db.get(Step, row.step)
            from src.app.people_flows.service import due_date
            relevant = completed if event.event_type.endswith(("completed", "step_completed")) else entered or current
            owner = row.assignee or (current.owner if current else None)
            assignee = None
            if owner:
                owner_kind, _, owner_id = owner.partition(":")
                if owner_id.isdigit():
                    if owner_kind == "group":
                        from src.app.groups.models.database.models import Group
                        group = db.get(Group, int(owner_id))
                        assignee = group.name if group else None
                    elif owner_kind == "user":
                        from src.app.users.models.database.models import User
                        user = db.get(User, int(owner_id))
                        assignee = name(db, user.person_id) if user else None
            lines = [field("Person", name(db, row.person)), field("Flow", flow.name if flow else None),
                     field("Completed step", completed.name if completed else None),
                     field("Entered step", entered.name if entered else None),
                     field("Current step", current.name if current and current != entered else None),
                     field("Assigned to (current)", assignee),
                     field("Due", date_label(due_date(row, current) if current else row.deadline)),
                     field("Task instructions", relevant.instructions if relevant else None, 800)]
    return bounded(lines)


def safe_summary(db, event):
    """The allowlisted, non-private summary for any authorized notification recipient.

    No group mapping is assumed for direct recipients. A private calendar
    event stays private, and People Flow/person/task details stay protected.
    The caller must still verify that the notification itself is authorized.
    """
    return details(db, event, shared=True) or None


def recipient_details(db, user_id, event):
    from src.app.domain_events.dispatch import visible_to_recipient
    if user_id and visible_to_recipient(db, user_id, event):
        return details(db, event)
    return safe_summary(db, event)


def message(db, event, label, *, user_id=None, shared=False, shared_group_id=None):
    content = details(db, event, shared=True, shared_group_id=shared_group_id) if shared else recipient_details(db, user_id, event)
    if content is None or (shared and not content):
        return tr(GENERIC)
    return "\n".join(filter(None, (label, content)))
