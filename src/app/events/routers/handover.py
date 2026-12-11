from datetime import date, datetime
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError

from src.app.events.models.database.handover import ServiceHandover
from src.app.events.models.database.models import EventOccurrence
from src.app.events.routers.event import _handle
from src.app.events.services.eventService import EventService
from src.app.sermons.access import get_sermon_actor
from src.app.events.permissions import allows_plan, require_plan

router = APIRouter(tags=["Events"])
ROUTE = "/events/occurrences/{series_id}/{original_date}/handover"


class HandoverInput(BaseModel):
    note: str = Field("", max_length=2000)


class PreviousHandover(BaseModel):
    note: str
    date: date


class HandoverView(BaseModel):
    note: str = ""
    can_edit: bool = False
    previous: PreviousHandover | None = None


def _local_now():
    return datetime.now(ZoneInfo("Africa/Johannesburg"))


def _can_edit(occurrence) -> bool:
    now = _local_now()
    return occurrence.status != "cancelled" and (
        occurrence.date < now.date()
        or (occurrence.date == now.date() and occurrence.end_time is not None
            and occurrence.end_time <= now.time())
    )


def _previous_handover(db, service, actor, occurrence, record):
    day = func.coalesce(EventOccurrence.moved_to_date, EventOccurrence.original_date)
    eligible = (
        db.query(ServiceHandover.note, day.label("date"), EventOccurrence.series_id, EventOccurrence.original_date)
        .join(EventOccurrence, EventOccurrence.id == ServiceHandover.occurrence_id)
        .filter(ServiceHandover.note.isnot(None), EventOccurrence.status != "cancelled",
                day < occurrence.date, day <= _local_now().date())
    )
    candidates = []
    if record and record.source_occurrence_id:
        candidates.extend(eligible.filter(EventOccurrence.id == record.source_occurrence_id).all())
    candidates.extend(eligible.filter(EventOccurrence.series_id == occurrence.series_id)
                      .order_by(day.desc(), EventOccurrence.id.desc()).limit(50).all())
    for previous in candidates:
        plan = service.get_plan(previous.series_id, previous.original_date)
        if allows_plan(db, actor, plan):
            return PreviousHandover(note=previous.note, date=previous.date)
    return None


def _make_view(service, actor, plan, record):
    occurrence = plan.occurrence
    return HandoverView(
        note=(record.note or "") if record else "",
        can_edit=_can_edit(occurrence) and not service.dao.get_series(occurrence.series_id).archived_at
                 and allows_plan(service.dao.db, actor, plan, "services.edit"),
        previous=_previous_handover(service.dao.db, service, actor, occurrence, record),
    )


@router.get(ROUTE, response_model=HandoverView)
def read_handover(series_id: int, original_date: date, response: Response,
                  service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    response.headers["Cache-Control"] = "private, no-store"
    plan = _handle(service.get_plan, series_id, original_date)
    require_plan(service.dao.db, actor, plan)
    occurrence = plan.occurrence
    record = service.dao.db.get(ServiceHandover, occurrence.id) if occurrence.id else None
    return _make_view(service, actor, plan, record)


@router.put(ROUTE, response_model=HandoverView)
def save_handover(series_id: int, original_date: date, payload: HandoverInput, response: Response,
                  service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    response.headers["Cache-Control"] = "private, no-store"
    plan = _handle(service.get_plan, series_id, original_date)
    require_plan(service.dao.db, actor, plan)
    occurrence = plan.occurrence
    require_plan(service.dao.db, actor, plan, "services.edit")
    if not _can_edit(occurrence):
        raise HTTPException(status_code=409, detail="Handover notes can be saved after this service.")
    db = service.dao.db
    series = service.dao.get_series(series_id)
    if series.archived_at:
        raise HTTPException(status_code=409, detail="This service is archived.")
    try:
        saved_occurrence = service._materialise(series, original_date, commit=False)
        db.flush()
        saved_occurrence = db.query(EventOccurrence).filter_by(id=saved_occurrence.id).populate_existing().with_for_update().one()
        require_plan(db, actor, service._plan_view(series, original_date, saved_occurrence), "services.edit")
        if saved_occurrence.status == "cancelled":
            raise HTTPException(status_code=409, detail="This service was cancelled.")
        record = db.get(ServiceHandover, saved_occurrence.id)
        if record is None:
            record = ServiceHandover(occurrence_id=saved_occurrence.id)
            db.add(record)
        record.note = payload.note.strip() or None
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(status_code=409, detail="The service changed. Reload and try again.") from exc
    return _make_view(service, actor, plan, record)
