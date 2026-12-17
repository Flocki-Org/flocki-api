from datetime import date
from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from src.app.domain_events import registry as domain_events
from src.app.access.service import load_grants
from src.app.church.models.database.models import Church
from src.app.database import get_db
from src.app.events.models.database.models import EventOccurrence, ServicePlanItem
from src.app.events.services.eventService import (
    EventService, InvalidEventException, NoOccurrenceException, NoOrderOfServiceException, NoSeriesException,
)
from src.app.sermons.access import get_sermon_actor
from src.app.rosters.preaching import preacher_values, preaching_slot
from src.app.events.permissions import (
    allows_plan, forbid, grant_scopes, has_global, require_permission, require_plan,
)
from src.app.sermons.models import Sermon, SermonSeries
from src.app.sermons.schemas import PrivateNotes, SermonInput, SeriesInput, ServiceLink, ShareStatus
from src.app.sermons.service import (
    clean, display_name, linked_row, lock_occurrence, save_new_sermon, sermon_for_update,
    verify_preacher, verify_series,
)

NO_STORE = {"Cache-Control": "private, no-store"}


def prevent_caching(response: Response):
    response.headers.update(NO_STORE)


router = APIRouter(prefix="/sermons", tags=["Sermons"], dependencies=[Depends(prevent_caching)])
MAX_IMAGE_BYTES = 6 * 1024 * 1024


def series_values(series):
    return {"id": series.id, "name": series.name, "bible_book": series.bible_book, "description": series.description}


def get_sermon(db, id):
    item = db.get(Sermon, id)
    if item is None:
        raise HTTPException(status_code=404, detail="Sermon not found")
    return item


def service_values(row):
    occurrence = row.occurrence if row is not None else None
    if not occurrence:
        return None
    series = occurrence.series
    return {
        "series_id": occurrence.series_id, "original_date": occurrence.original_date,
        "date": occurrence.moved_to_date or occurrence.original_date,
        "title": occurrence.title or series.title,
        "start_time": occurrence.start_time or series.start_time,
        "cancelled": occurrence.status == "cancelled" or series.archived_at is not None,
    }


def can_access(db, actor, permission, item):
    scopes = grant_scopes(db, actor, permission)
    return "global" in scopes or bool(
        "own" in scopes and actor.person_id is not None and item.preacher_id == actor.person_id
    )


def require_sermon(db, actor, permission, item):
    if not can_access(db, actor, permission, item):
        forbid()


def view(db, item, actor, row=None, *, grants=None):
    include_roster = grants is None  # List responses already carry shared grants; avoid a roster query per sermon.
    if grants is None:
        grants = {(g.permission, g.scope) for g in load_grants(db, actor.person_id, user_id=actor.id)}
    can_edit = ("sermons.edit", "global") in grants
    own_edit = ("sermons.edit", "own") in grants and actor.person_id is not None and item.preacher_id == actor.person_id
    service = service_values(row)
    rostered = (preacher_values(db, preaching_slot(db, service["series_id"], service["original_date"]))
                if include_roster and service and not service["cancelled"] else None)
    return {
        "id": item.id, "title": item.title, "passage": item.passage, "preacher_id": item.preacher_id,
        "preacher_name": display_name(item.preacher, item.preacher_name), "series_id": item.series_id,
        "series_name": item.series.name if item.series else None, "youtube_url": item.youtube_url,
        "has_image": bool(item.image_present), "summary": item.summary, "service_notes": item.service_notes,
        "share_ready": bool(item.share_ready), "revision": item.revision,
        "can_view_private": ("sermons.private_view", "global") in grants,
        "can_edit_private": ("sermons.private_edit", "global") in grants,
        "can_edit": can_edit or own_edit,
        "can_manage_link": can_edit and ("services.edit", "global") in grants,
        "can_manage_media": can_edit,
        "service": service, "rostered_preacher": rostered,
    }


def finish(db, *, new_sermon=None):
    try:
        if new_sermon is not None:
            save_new_sermon(db, new_sermon)
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Another edit changed this record. Reload and try again.") from exc


@router.get("/series")
def list_series(db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    query = select(SermonSeries).order_by(SermonSeries.name_key)
    if not has_global(db, actor, "sermon_series.view"):
        if "own" not in grant_scopes(db, actor, "sermons.view") or actor.person_id is None:
            forbid()
        query = query.where(SermonSeries.id.in_(
            select(Sermon.series_id).where(Sermon.preacher_id == actor.person_id)
        ))
    return [series_values(s) for s in db.scalars(query)]


@router.post("/series", status_code=201)
def new_series(payload: SeriesInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "sermon_series.create")
    name = clean(payload.name)
    if not name:
        raise HTTPException(422, "Enter a series name")
    item = SermonSeries(name=name, name_key=name.casefold(), bible_book=clean(payload.bible_book),
                        description=clean(payload.description))
    db.add(item)
    finish(db)
    return series_values(item)


@router.put("/series/{id}")
def edit_series(id: int, payload: SeriesInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "sermon_series.edit")
    item = db.get(SermonSeries, id)
    if item is None:
        raise HTTPException(404, "Series not found")
    name = clean(payload.name)
    if not name:
        raise HTTPException(422, "Enter a series name")
    item.name = name
    item.name_key = name.casefold()
    item.bible_book = clean(payload.bible_book)
    item.description = clean(payload.description)
    finish(db)
    return series_values(item)


@router.get("")
def list_sermons(q: str = Query("", max_length=160), series_id: int | None = None, missing_recording: bool = False,
                 page: int = Query(1, ge=1, le=10000), db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    base = (select(Sermon, ServicePlanItem).outerjoin(ServicePlanItem, ServicePlanItem.sermon_id == Sermon.id)
            .outerjoin(EventOccurrence, EventOccurrence.id == ServicePlanItem.occurrence_id)
            .options(joinedload(Sermon.preacher), joinedload(Sermon.series),
                     joinedload(ServicePlanItem.occurrence).joinedload(EventOccurrence.series)))
    scopes = grant_scopes(db, actor, "sermons.view")
    if "global" not in scopes:
        if "own" not in scopes or actor.person_id is None:
            forbid()
        base = base.where(Sermon.preacher_id == actor.person_id)
    search = clean(q)
    if search:
        from src.app.people.models.database.models import Person
        like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        base = base.outerjoin(Person, Sermon.preacher_id == Person.id).where(or_(
            Sermon.title.ilike(like, escape="\\"), Sermon.passage.ilike(like, escape="\\"),
            Sermon.preacher_name.ilike(like, escape="\\"),
            (func.coalesce(Person.first_name, "") + " " + func.coalesce(Person.last_name, "")).ilike(like, escape="\\"),
            Person.preferred_name.ilike(like, escape="\\"),
        ))
    if series_id:
        base = base.where(Sermon.series_id == series_id)
    if missing_recording:
        base = base.where(Sermon.youtube_url.is_(None))
    total = db.scalar(select(func.count()).select_from(base.order_by(None).subquery()))
    effective_date = func.coalesce(EventOccurrence.moved_to_date, EventOccurrence.original_date)
    entries = db.execute(base.order_by(effective_date.desc().nullslast(), Sermon.id.desc())
                         .offset((page - 1) * 30).limit(30)).all()
    grants = {(g.permission, g.scope) for g in load_grants(db, actor.person_id, user_id=actor.id)}
    return {"items": [view(db, item, actor, row, grants=grants) for item, row in entries], "total": total, "page": page}


@router.get("/sharing-settings")
def sharing_defaults(db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "sermons.view")
    church_name = db.scalar(select(Church.name).order_by(Church.id).limit(1))
    return {"church_name": church_name}


@router.get("/service-options")
def sermon_service_options(day: date, service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    db = service.dao.db
    require_permission(db, actor, "sermons.create")
    require_permission(db, actor, "sermons.edit")
    require_permission(db, actor, "services.edit")
    choices = []
    for view in service.list_occurrences(day, day, include_cancelled=False, order_of_service_only=True):
        plan = service.get_plan(view.series_id, view.original_date)
        if not (allows_plan(db, actor, plan, "services.view") and allows_plan(db, actor, plan, "services.edit")):
            continue
        if plan.status == "final" and not allows_plan(db, actor, plan, "services.finalise"):
            continue
        if any(row.item_type == "sermon" and (row.sermon_id or clean(row.title) or clean(row.scripture_reference)
               or clean(row.notes)) for row in plan.items):
            continue
        choices.append(dict(series_id=view.series_id, original_date=view.original_date, date=view.date,
                            title=view.title, start_time=view.start_time, cancelled=False,
                            rostered_preacher=plan.rostered_preacher))
    return choices


@router.get("/{id}")
def get(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = get_sermon(db, id)
    require_sermon(db, actor, "sermons.view", item)
    return view(db, item, actor, linked_row(db, id))


def update_fields(db, item, payload, actor, creating=False):
    data = payload.model_dump(exclude_unset=True, exclude={"revision", "service"})
    if "title" in data and not clean(data["title"]):
        raise HTTPException(422, "Enter a sermon title")
    if not creating and not has_global(db, actor, "sermons.edit"):
        if any(data[key] != getattr(item, key) for key in {"preacher_id", "preacher_name", "series_id"} & data.keys()):
            raise HTTPException(403, "Only a sermon editor can change its preacher or series")
        # Do not apply edits to ownership fields even if the browser echoed them.
        data = {key: value for key, value in data.items() if key not in {"preacher_id", "preacher_name", "series_id"}}
    if "preacher_id" in data:
        verify_preacher(db, data["preacher_id"])
    if "series_id" in data:
        verify_series(db, data["series_id"])
    if data.get("preacher_id"):
        data["preacher_name"] = None
    for key, value in data.items():
        setattr(item, key, clean(value) if isinstance(value, str) else value)


@router.post("", status_code=201)
def create(payload: SermonInput, service: EventService = Depends(EventService),
           db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "sermons.create")
    item = Sermon(created_by_user_id=actor.id)
    update_fields(db, item, payload, actor, True)
    if payload.service and not all(has_global(db, actor, permission) for permission in ("sermons.edit", "services.edit")):
        forbid()
    if payload.service:
        return attach_to_service(None, payload.service, service, db, actor, new_sermon=item)
    finish(db, new_sermon=item)
    return view(db, item, actor)


@router.put("/{id}")
def edit(id: int, payload: SermonInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    require_sermon(db, actor, "sermons.view", item)
    require_sermon(db, actor, "sermons.edit", item)
    if item.revision != payload.revision:
        raise HTTPException(409, "This sermon changed. Reload before saving.")
    update_fields(db, item, payload, actor)
    item.revision += 1
    finish(db)
    return view(db, item, actor, linked_row(db, id))


@router.put("/{id}/service")
def link(id: int, payload: ServiceLink, service: EventService = Depends(EventService),
         db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "sermons.view")
    require_permission(db, actor, "sermons.edit")
    return attach_to_service(id, payload, service, db, actor)


def attach_to_service(id, payload, service, db, actor, *, new_sermon=None):
    # EventService and this route share FastAPI's request-scoped session.
    try:
        series = service._require_series(payload.series_id)
        service._require_order_of_service(series)
        occurrence = service._materialise(series, payload.original_date, commit=False)
    except (InvalidEventException, NoOccurrenceException, NoOrderOfServiceException, NoSeriesException) as exc:
        raise HTTPException(404, "Service not available") from exc
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Service changed. Reload and try again.") from exc
    occurrence = lock_occurrence(db, occurrence)
    if series.archived_at or service._single_view(series, payload.original_date, occurrence).status == "cancelled":
        raise HTTPException(409, "Choose a scheduled service")
    plan = service._plan_view(series, payload.original_date, occurrence)
    require_plan(db, actor, plan)
    require_plan(db, actor, plan, "services.edit")
    if plan.status == "final":
        require_plan(db, actor, plan, "services.finalise")
    item = new_sermon if new_sermon is not None else sermon_for_update(db, id)
    current = None if new_sermon is not None else linked_row(db, id)
    if current:
        if current.occurrence_id == occurrence.id:
            return view(db, item, actor, current)
        raise HTTPException(409, "Unlink this sermon from its current service first")
    if not occurrence.plan_initialised:
        template = [service._clone_item(r) for r in service.dao.template_items(series.id)]
        service.dao.replace_occurrence_items(occurrence.id, template)
        occurrence.plan_initialised = True
        db.flush()
    rows = service.dao.occurrence_items(occurrence.id)
    candidates = [r for r in rows if r.item_type == "sermon"]
    if any(r.sermon_id or clean(r.title) or clean(r.scripture_reference) or r.person_id
           or clean(r.person_name) or clean(r.notes) for r in candidates):
        raise HTTPException(409, "This service already has a sermon. Open the service plan to edit it.")
    if candidates:
        row = candidates[0]
    else:
        row = ServicePlanItem(occurrence_id=occurrence.id, item_type="sermon",
                              position=len(rows), duration_minutes=30)
        db.add(row)
    if not item.preacher_id and not clean(item.preacher_name):
        slot = preaching_slot(db, series.id, payload.original_date)
        if slot:
            item.preacher_id = slot.person_id
            if new_sermon is None:
                item.revision += 1
    if new_sermon is not None:
        save_new_sermon(db, item)
    row.sermon_id = item.id
    finish(db)
    return view(db, item, actor, row)


@router.delete("/{id}/service")
def unlink(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    require_permission(db, actor, "sermons.view")
    require_permission(db, actor, "sermons.edit")
    # Only globally authorized service editors can remove a link from here.
    require_permission(db, actor, "services.edit")
    require_permission(db, actor, "services.view")
    initial = linked_row(db, id)
    if initial and initial.occurrence:
        locked = lock_occurrence(db, initial.occurrence)
        if locked.plan_status == "final":
            require_permission(db, actor, "services.finalise")
    item = sermon_for_update(db, id)
    row = linked_row(db, id)
    if row:
        # Keep the slot and schedule without silently recreating a second sermon.
        row.sermon_id = row.title = row.scripture_reference = row.person_id = row.person_name = row.notes = None
    finish(db)
    return view(db, item, actor)


@router.get("/{id}/private-notes", response_model=PrivateNotes)
def get_private(id: int, response: Response, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = get_sermon(db, id)
    require_sermon(db, actor, "sermons.view", item)
    require_permission(db, actor, "sermons.private_view")
    response.headers.update(NO_STORE)
    return PrivateNotes(outline=item.outline, manuscript=item.manuscript)


@router.put("/{id}/private-notes", response_model=PrivateNotes)
def save_private(id: int, payload: PrivateNotes, response: Response, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    require_sermon(db, actor, "sermons.view", item)
    require_permission(db, actor, "sermons.private_edit")
    item.outline, item.manuscript = clean(payload.outline), clean(payload.manuscript)
    finish(db)
    response.headers.update(NO_STORE)
    return PrivateNotes(outline=item.outline, manuscript=item.manuscript)


@router.put("/{id}/share-status")
def share_status(id: int, payload: ShareStatus, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    require_permission(db, actor, "sermons.edit")
    if payload.ready and not clean(item.title):
        raise HTTPException(422, "Add a title before marking this sermon ready")
    became_ready = payload.ready and not item.share_ready
    item.share_ready = int(payload.ready)
    if became_ready:
        domain_events.publish(db, "sermon.share_ready", entity_id=item.id, actor_id=actor.id, scope_id=None)
    finish(db)
    # Marking ready never makes this record or its image publicly accessible.
    return view(db, item, actor, linked_row(db, id))


@router.get("/{id}/image")
def get_image(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = get_sermon(db, id)
    require_sermon(db, actor, "sermons.view", item)
    if not item.image_present or not item.image:
        raise HTTPException(404, "No sermon image")
    return Response(item.image, media_type="image/jpeg", headers={**NO_STORE, "X-Content-Type-Options": "nosniff"})


@router.put("/{id}/image")
def upload_image(id: int, file: UploadFile, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    require_permission(db, actor, "sermons.edit")
    raw = file.file.read(MAX_IMAGE_BYTES + 1)
    if len(raw) > MAX_IMAGE_BYTES:
        raise HTTPException(413, "Choose an image under 6 MB")
    try:
        with Image.open(BytesIO(raw), formats=["JPEG", "PNG", "WEBP"]) as uploaded:
            if uploaded.width * uploaded.height > 18_000_000:
                raise ValueError("Image too large")
            oriented = ImageOps.exif_transpose(uploaded)
            oriented.thumbnail((1600, 1600))
            output = BytesIO()
            oriented.convert("RGB").save(output, format="JPEG", quality=86, optimize=True)
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise HTTPException(422, "Choose a valid JPEG, PNG, or WebP image") from exc
    item.image, item.image_present = output.getvalue(), 1
    finish(db)
    return view(db, item, actor, linked_row(db, id))


@router.delete("/{id}/image")
def remove_image(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    require_permission(db, actor, "sermons.edit")
    item.image, item.image_present = None, 0
    finish(db)
    return view(db, item, actor, linked_row(db, id))
