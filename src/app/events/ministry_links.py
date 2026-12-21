"""Event types serve ministries through explicit links that staff can edit.

Preloaded event types start with default links by ministry type. Defaults are written
once: when the preloaded types are first created, when a matching ministry is created,
and once for existing churches by schema revision. Nothing re-adds a link staff removed.
"""
from sqlalchemy import delete, insert, select

from src.app.departments.models.database.models import Department, DepartmentGroup
from src.app.events.models.database.models import EventSeries, EventType, EventTypeMinistry
from src.app.groups.models.database.models import Group

SERVICE_TEAMS = ("service-leading", "preaching", "worship", "corporate-bible-reading", "ushers", "hospitality")
# Original preloaded name → (stable key, default ministry types).
PRELOADED = {
    "Sunday Service": ("sunday-service", SERVICE_TEAMS),
    "Special Service": ("special-service", SERVICE_TEAMS),
    "Bible Study": ("bible-study", ("bible-study",)),
    "Prayer Meeting": ("prayer-meeting", ("prayer",)),
    "Youth / Kids": ("youth-kids", ("youth", "childrens-ministry")),
    "Ministry Gathering": ("ministry-gathering", ()),
    "Social / Community": ("social-community", ("outreach",)),
    "Church Meeting": ("church-meeting", ("eldership", "diaconate")),
}
DEFAULTS = {key: ministry_types for key, ministry_types in PRELOADED.values()}

links = EventTypeMinistry.__table__


def seed_key(name):
    entry = PRELOADED.get(name)
    return entry[0] if entry else None


def default_ministry_types(key):
    return list(DEFAULTS.get(key, ()))


def _add(db, pairs):
    existing = set(db.execute(select(links.c.event_type_id, links.c.department_id)).all())
    rows = [dict(event_type_id=t, department_id=d) for t, d in sorted(set(pairs) - existing)]
    if rows:
        db.execute(insert(links), rows)


def link_defaults_for_ministry(db, department_id, ministry_key):
    """Call once, when a ministry is created."""
    keys = [key for key, ministry_types in DEFAULTS.items() if ministry_key in ministry_types]
    if not keys:
        return
    type_ids = db.scalars(select(EventType.id).where(EventType.seed_key.in_(keys))).all()
    _add(db, [(type_id, department_id) for type_id in type_ids])


def link_defaults_for_types(db):
    """Call once, when the preloaded event types are created or first identified."""
    types = db.execute(select(EventType.id, EventType.seed_key).where(EventType.seed_key.is_not(None))).all()
    ministries = db.execute(select(Department.id, Department.ministry_key).where(Department.ministry_key.is_not(None))).all()
    _add(db, [(type_id, department_id) for type_id, key in types for department_id, ministry_key in ministries
              if ministry_key in DEFAULTS.get(key, ())])


def identify_preloaded_types(db):
    """Existing churches: match the original names once. A renamed type stays unlinked."""
    for name, (key, _) in PRELOADED.items():
        if db.scalar(select(EventType.id).where(EventType.seed_key == key)) is None:
            db.execute(EventType.__table__.update().where(
                EventType.name == name, EventType.seed_key.is_(None)).values(seed_key=key))


def ministry_type_ids(db, department_id):
    return set(db.scalars(select(links.c.event_type_id).where(links.c.department_id == department_id)))


def ministries_for_types(db, type_ids):
    result = {type_id: [] for type_id in type_ids}
    if not type_ids:
        return result
    rows = db.execute(select(links.c.event_type_id, Department.id, Department.name)
                      .join(Department, Department.id == links.c.department_id)
                      .where(links.c.event_type_id.in_(type_ids)).order_by(Department.name, Department.id))
    for type_id, department_id, name in rows:
        result[type_id].append({"id": department_id, "name": name})
    return result


def replace_for_type(db, type_id, department_ids):
    db.execute(delete(links).where(links.c.event_type_id == type_id))
    _add(db, [(type_id, department_id) for department_id in set(department_ids)])


def replace_for_ministry(db, department_id, type_ids):
    db.execute(delete(links).where(links.c.department_id == department_id))
    _add(db, [(type_id, department_id) for type_id in set(type_ids)])


def ministry_group_ids(db, department_id):
    return set(db.scalars(select(Group.id).where(Group.department_id == department_id))) | set(
        db.scalars(select(DepartmentGroup.group_id).where(DepartmentGroup.department_id == department_id)))


def ministry_series_filter(db, department_id):
    """A series belongs to a ministry through its event type, or through a group in the ministry."""
    type_ids = ministry_type_ids(db, department_id)
    group_ids = ministry_group_ids(db, department_id)
    return lambda event_type_id, group_id: event_type_id in type_ids or (group_id is not None and group_id in group_ids)


def series_ids_for(db, *, department_id=None, group_id=None):
    query = select(EventSeries.id, EventSeries.event_type_id, EventSeries.group_id).where(
        EventSeries.status == "active", EventSeries.archived_at.is_(None))
    if group_id is not None:
        return set(db.scalars(query.with_only_columns(EventSeries.id).where(EventSeries.group_id == group_id)))
    belongs = ministry_series_filter(db, department_id)
    return {row.id for row in db.execute(query) if belongs(row.event_type_id, row.group_id)}
