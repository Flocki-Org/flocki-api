"""Canonical sermon records and service-row synchronisation."""
from fastapi import HTTPException
from sqlalchemy import select

from src.app.domain_events import registry as domain_events
from src.app.events.models.database.models import EventOccurrence, ServicePlanItem
from src.app.people.models.database.models import Person
from src.app.sermons.access import is_admin
from src.app.sermons.models import Sermon, SermonSeries


def clean(value):
    return (value or "").strip() or None


def display_name(preacher, fallback=None):
    if preacher:
        return " ".join(filter(None, [preacher.preferred_name or preacher.first_name, preacher.last_name]))
    return fallback


def sermon_for_update(db, sermon_id):
    sermon = db.scalar(select(Sermon).where(Sermon.id == sermon_id).execution_options(populate_existing=True).with_for_update())
    if sermon is None:
        raise HTTPException(status_code=404, detail="Sermon not found")
    return sermon


def linked_row(db, sermon_id):
    return db.scalar(select(ServicePlanItem).where(ServicePlanItem.sermon_id == sermon_id))


def verify_preacher(db, preacher_id):
    if preacher_id and db.get(Person, preacher_id) is None:
        raise HTTPException(status_code=422, detail="Choose an existing preacher")


def verify_series(db, series_id):
    if series_id and db.get(SermonSeries, series_id) is None:
        raise HTTPException(status_code=422, detail="Choose an existing sermon series")


def is_unassigned_author(actor, sermon):
    return (actor is not None and actor.id is not None and actor.id == sermon.created_by_user_id
            and sermon.preacher_id is None and not sermon.manuscript and not sermon.outline)


def can_move_preacher(actor, sermon):
    # Internal service calls have no HTTP actor; the authenticated route always supplies one.
    return actor is None or can_link(actor, sermon)


def can_link(actor, sermon):
    return (is_admin(actor) or (actor.person_id is not None and actor.person_id == sermon.preacher_id)
            or is_unassigned_author(actor, sermon))


def save_new_sermon(db, sermon):
    db.add(sermon)
    db.flush()
    domain_events.publish(db, "sermon.created", entity_id=sermon.id, actor_id=sermon.created_by_user_id, scope_id=None)


def sync_plan_sermons(db, occurrence, inputs, rows, actor, *, full_editor=False):
    existing_rows = list(db.scalars(select(ServicePlanItem).where(
        ServicePlanItem.occurrence_id == occurrence.id, ServicePlanItem.item_type == "sermon",
        ServicePlanItem.sermon_id.is_not(None)).order_by(ServicePlanItem.position)))
    existing = {row.sermon_id: row for row in existing_rows}
    seen = set()
    incoming_sermons = sum(item.item_type == "sermon" for item in inputs)
    for item, row in zip(inputs, rows):
        if item.item_type != "sermon":
            continue
        fields = dict(title=clean(item.title), passage=clean(item.scripture_reference),
                      preacher_id=item.person_id, preacher_name=None if item.person_id else clean(item.person_name),
                      service_notes=clean(item.notes))
        sermon_id = item.sermon_id
        if "sermon_id" not in item.model_fields_set and len(existing) == incoming_sermons == 1:
            # Older editors had no link field. A sole existing sermon stays linked.
            sermon_id = next(iter(existing))
        if sermon_id:
            if sermon_id in seen or sermon_id not in existing:
                raise HTTPException(status_code=409, detail="This sermon link changed. Reload the service plan.")
            seen.add(sermon_id)
            sermon = sermon_for_update(db, sermon_id)
            changed = {key: value for key, value in fields.items() if getattr(sermon, key) != value}
            if changed:
                if item.sermon_revision is not None and item.sermon_revision != sermon.revision:
                    raise HTTPException(status_code=409, detail="This sermon was edited elsewhere. Reload before changing its details.")
                if "preacher_id" in changed and not full_editor and not can_move_preacher(actor, sermon):
                    raise HTTPException(status_code=403, detail="Only an administrator or the current preacher can change the linked preacher")
                for key, value in changed.items():
                    setattr(sermon, key, value)
                sermon.revision += 1
        elif any(value is not None for value in fields.values()):
            sermon = Sermon(created_by_user_id=actor.id if actor else None, **fields)
            save_new_sermon(db, sermon)
        else:
            continue
        row.sermon_id = sermon.id


def lock_occurrence(db, occurrence):
    return db.scalar(select(EventOccurrence).where(EventOccurrence.id == occurrence.id).execution_options(populate_existing=True).with_for_update())
