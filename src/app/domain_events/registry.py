"""Stable event names and deliberately small, transactional envelopes."""
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from src.app.domain_events.models import DomainEvent, EventType


@dataclass(frozen=True)
class Definition:
    label: str
    scope_kind: str
    permission: str
    section: str
    target_type: str | None = None
    legacy_kind: str | None = None

    @property
    def filter_kinds(self):
        return {
            "global": (),
            "optional": ("group",),
            "group": ("group",),
            "party": ("group",),
        }[self.scope_kind]

    def accepts_filter(self, group_id, role_id):
        if group_id is not None and role_id is not None:
            return False
        if group_id is not None:
            return "group" in self.filter_kinds
        if role_id is not None:
            return False
        return self.scope_kind != "group"


CATALOG = {
    "people_flow.step_entered": Definition("People Flow step entered", "global", "people_flows.view", "people_flows"),
    "people_flow.step_completed": Definition("People Flow step completed", "global", "people_flows.view", "people_flows"),
    "ministry_task.column_entered": Definition("Ministry task entered a column", "global", "departments.view", "ministry_tasks", "ministry_task"),
    "ministry_task.column_left": Definition("Ministry task left a column", "global", "departments.view", "ministry_tasks", "ministry_task"),
    "sermon.created": Definition("Sermon created", "global", "sermons.view", "sermons", "sermon", "sermon_created"),
    "sermon.share_ready": Definition("Sermon ready to share", "global", "sermons.view", "sermons", "sermon"),
    "person.created": Definition("Person added", "global", "people.view", "people", "person", "person_created"),
    "calendar.event_created": Definition("Calendar event created", "optional", "events.view", "calendar", "series", "event_created"),
    "people_flow.enrolled": Definition("Person entered a People Flow", "party", "people_flows.view", "people_flows"),
    "people_flow.task_assigned": Definition("People Flow task assigned", "party", "people_flows.view", "people_flows"),
    "people_flow.task_advanced": Definition("People Flow task moved", "party", "people_flows.view", "people_flows"),
    "people_flow.task_completed": Definition("People Flow task completed", "party", "people_flows.view", "people_flows"),
    "service_plan.finalized": Definition("Service plan marked final", "global", "services.view", "services", "occurrence", "service_final"),
}


def seed_catalogue(db):
    """Seed stable catalogue keys idempotently; rules survive changes to labels."""
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else postgres_insert
    known = {row.key: (row.label, row.scope_kind) for row in db.scalars(select(EventType))}
    for key, definition in CATALOG.items():
        if known.get(key) == (definition.label, definition.scope_kind):
            continue
        values = {"label": definition.label, "scope_kind": definition.scope_kind}
        db.execute(insert(EventType).values(key=key, **values)
                   .on_conflict_do_update(index_elements=[EventType.key], set_=values))


def publish(db, event_type, *, entity_id, actor_id=None, scope_id=None, scope_role_id=None):
    """Add one envelope to the caller's transaction without fan-out or external I/O."""
    definition = CATALOG[event_type]
    if (type(entity_id) is not int or entity_id <= 0
            or any(value is not None and (type(value) is not int or value <= 0)
                   for value in (actor_id, scope_id, scope_role_id))):
        raise ValueError("Domain event requires positive database identifiers")
    if not definition.accepts_filter(scope_id, scope_role_id):
        raise ValueError("Event does not accept this activity party")
    event = DomainEvent(event_type=event_type, entity_id=entity_id, actor_id=actor_id,
                       scope_id=scope_id, scope_role_id=scope_role_id)
    db.add(event)
    return event
