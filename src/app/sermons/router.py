from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from src.app.church.models.database.models import Church
from src.app.database import get_db
from src.app.events.models.database.models import EventOccurrence, ServicePlanItem
from src.app.events.services.eventService import (
    EventService, InvalidEventException, NoOccurrenceException, NoOrderOfServiceException, NoSeriesException,
)
from src.app.sermons.access import can_read_private, can_write_private, get_sermon_actor
from src.app.sermons.models import Sermon, SermonSeries
from src.app.sermons.schemas import PrivateNotes, SermonInput, SeriesInput, ServiceLink, ShareStatus
from src.app.sermons.service import (
    can_link, can_move_preacher, clean, display_name, linked_row, lock_occurrence, sermon_for_update,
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


def view(item, actor, row=None):
    leader = row.occurrence.service_leader_id if row and row.occurrence else None
    return {
        "id": item.id, "title": item.title, "passage": item.passage, "preacher_id": item.preacher_id,
        "preacher_name": display_name(item.preacher, item.preacher_name), "series_id": item.series_id,
        "series_name": item.series.name if item.series else None, "youtube_url": item.youtube_url,
        "has_image": bool(item.image_present), "summary": item.summary, "service_notes": item.service_notes,
        "share_ready": bool(item.share_ready), "revision": item.revision,
        "can_view_private": can_read_private(actor, item, leader), "can_edit_private": can_write_private(actor, item),
        "can_manage_link": can_link(actor, item), "service": service_values(row),
    }


def finish(db):
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="Another edit changed this record. Reload and try again.") from exc


@router.get("/series")
def list_series(db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    return [series_values(s) for s in db.scalars(select(SermonSeries).order_by(SermonSeries.name_key))]


@router.post("/series", status_code=201)
def new_series(payload: SeriesInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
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
    return {"items": [view(item, actor, row) for item, row in entries], "total": total, "page": page}


@router.get("/sharing-settings")
def sharing_defaults(db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    church_name = db.scalar(select(Church.name).order_by(Church.id).limit(1))
    return {"church_name": church_name}


@router.get("/{id}")
def get(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    return view(get_sermon(db, id), actor, linked_row(db, id))


def update_fields(db, item, payload, actor, creating=False):
    data = payload.model_dump(exclude_unset=True, exclude={"revision"})
    if "title" in data and not clean(data["title"]):
        raise HTTPException(422, "Enter a sermon title")
    if not creating and "preacher_id" in data and data["preacher_id"] != item.preacher_id and not can_move_preacher(actor, item):
        raise HTTPException(403, "You cannot change the preacher on this sermon")
    if "preacher_id" in data:
        verify_preacher(db, data["preacher_id"])
    if "series_id" in data:
        verify_series(db, data["series_id"])
    if data.get("preacher_id"):
        data["preacher_name"] = None
    for key, value in data.items():
        setattr(item, key, clean(value) if isinstance(value, str) else value)


@router.post("", status_code=201)
def create(payload: SermonInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = Sermon(created_by_user_id=actor.id)
    update_fields(db, item, payload, actor, True)
    db.add(item)
    finish(db)
    return view(item, actor)


@router.put("/{id}")
def edit(id: int, payload: SermonInput, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    if item.revision != payload.revision:
        raise HTTPException(409, "This sermon changed. Reload before saving.")
    update_fields(db, item, payload, actor)
    item.revision += 1
    finish(db)
    return view(item, actor, linked_row(db, id))


@router.put("/{id}/service")
def link(id: int, payload: ServiceLink, service: EventService = Depends(EventService),
         db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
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
    item = sermon_for_update(db, id)
    if not can_link(actor, item):
        raise HTTPException(403, "You cannot change this sermon’s service link")
    current = linked_row(db, id)
    if current:
        if current.occurrence_id == occurrence.id:
            return view(item, actor, current)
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
    row.sermon_id = item.id
    finish(db)
    return view(item, actor, row)


@router.delete("/{id}/service")
def unlink(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    initial = linked_row(db, id)
    if initial and initial.occurrence:
        lock_occurrence(db, initial.occurrence)
    item = sermon_for_update(db, id)
    if not can_link(actor, item):
        raise HTTPException(403, "You cannot change this sermon’s service link")
    row = linked_row(db, id)
    if row:
        # Keep the slot and schedule without silently recreating a second sermon.
        row.sermon_id = row.title = row.scripture_reference = row.person_id = row.person_name = row.notes = None
    finish(db)
    return view(item, actor)


@router.get("/{id}/private-notes", response_model=PrivateNotes)
def get_private(id: int, response: Response, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = get_sermon(db, id)
    row = linked_row(db, id)
    leader = row.occurrence.service_leader_id if row and row.occurrence else None
    if not can_read_private(actor, item, leader):
        raise HTTPException(403, "You cannot view these preaching notes")
    response.headers.update(NO_STORE)
    return PrivateNotes(outline=item.outline, manuscript=item.manuscript)


@router.put("/{id}/private-notes", response_model=PrivateNotes)
def save_private(id: int, payload: PrivateNotes, response: Response, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    if not can_write_private(actor, item):
        raise HTTPException(403, "You cannot edit these preaching notes")
    item.outline, item.manuscript = clean(payload.outline), clean(payload.manuscript)
    finish(db)
    response.headers.update(NO_STORE)
    return PrivateNotes(outline=item.outline, manuscript=item.manuscript)


@router.put("/{id}/share-status")
def share_status(id: int, payload: ShareStatus, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    if not can_link(actor, item):
        raise HTTPException(403, "You cannot change this sermon’s sharing status")
    if payload.ready and not clean(item.title):
        raise HTTPException(422, "Add a title before marking this sermon ready")
    item.share_ready = int(payload.ready)
    finish(db)
    # Marking ready never makes this record or its image publicly accessible.
    return view(item, actor, linked_row(db, id))


@router.get("/{id}/image")
def get_image(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = get_sermon(db, id)
    if not item.image_present or not item.image:
        raise HTTPException(404, "No sermon image")
    return Response(item.image, media_type="image/jpeg", headers={**NO_STORE, "X-Content-Type-Options": "nosniff"})


@router.put("/{id}/image")
def upload_image(id: int, file: UploadFile, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    if not can_link(actor, item):
        raise HTTPException(403, "You cannot change this sermon’s image")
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
    return view(item, actor, linked_row(db, id))


@router.delete("/{id}/image")
def remove_image(id: int, db: Session = Depends(get_db), actor=Depends(get_sermon_actor)):
    item = sermon_for_update(db, id)
    if not can_link(actor, item):
        raise HTTPException(403, "You cannot change this sermon’s image")
    item.image, item.image_present = None, 0
    finish(db)
    return view(item, actor, linked_row(db, id))
