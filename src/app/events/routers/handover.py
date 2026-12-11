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
from src.app.users.routers.login import get_current_user

router = APIRouter(tags=["Events"], dependencies=[Depends(get_current_user)])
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


def _previous_handover(db, occurrence, record):
    day = func.coalesce(EventOccurrence.moved_to_date, EventOccurrence.original_date)
    eligible = (
        db.query(ServiceHandover.note, day.label("date"))
        .join(EventOccurrence, EventOccurrence.id == ServiceHandover.occurrence_id)
        .filter(ServiceHandover.note.isnot(None), EventOccurrence.status != "cancelled",
                day < occurrence.date, day <= _local_now().date())
    )
    previous = None
    if record and record.source_occurrence_id:
        previous = eligible.filter(EventOccurrence.id == record.source_occurrence_id).first()
    if previous is None:
        previous = (
            eligible.filter(EventOccurrence.series_id == occurrence.series_id)
            .order_by(day.desc(), EventOccurrence.id.desc())
            .first()
        )
    return PreviousHandover(note=previous.note, date=previous.date) if previous else None


def _service_occurrence(service, series_id, original_date):
    occurrence = _handle(service.get_occurrence, series_id, original_date)
    if not occurrence.event_type.has_order_of_service:
        raise HTTPException(status_code=400, detail="This event does not have a service plan.")
    return occurrence


def _make_view(service, occurrence, record):
    return HandoverView(
        note=(record.note or "") if record else "",
        can_edit=_can_edit(occurrence) and not service.dao.get_series(occurrence.series_id).archived_at,
        previous=_previous_handover(service.dao.db, occurrence, record),
    )


@router.get(ROUTE, response_model=HandoverView)
def read_handover(series_id: int, original_date: date, response: Response,
                  service: EventService = Depends(EventService)):
    response.headers["Cache-Control"] = "private, no-store"
    occurrence = _service_occurrence(service, series_id, original_date)
    record = service.dao.db.get(ServiceHandover, occurrence.id) if occurrence.id else None
    return _make_view(service, occurrence, record)


@router.put(ROUTE, response_model=HandoverView)
def save_handover(series_id: int, original_date: date, payload: HandoverInput, response: Response,
                  service: EventService = Depends(EventService)):
    response.headers["Cache-Control"] = "private, no-store"
    occurrence = _service_occurrence(service, series_id, original_date)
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
    return _make_view(service, occurrence, record)
