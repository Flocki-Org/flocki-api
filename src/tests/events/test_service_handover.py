from datetime import date, time

import pytest
from fastapi import HTTPException, Response
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.access.service import bootstrap_superadmin
from src.app.users.models.database.models import User
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.events import CreateEvent, DuplicateEvent, PlanInput, RecurrenceInput
from src.app.events.routers.handover import HandoverInput, read_handover, save_handover
from src.app.events.services.eventService import EventService
from src.app.model_registry import import_all_models
from src.app.seed import ReferenceSeed


@pytest.fixture()
def setup_handover():
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with sessionmaker(bind=engine)() as db:
        ReferenceSeed(db).seed()
        actor = User(email="handover-admin@example.test", password="not-used", enabled=True)
        db.add(actor)
        db.flush()
        bootstrap_superadmin(db, actor.id)
        service = EventService(EventDAO(db))
        service_type = next(event_type for event_type in service.list_types() if event_type.name == "Sunday Service")
        series = service.create(CreateEvent(
            event_type_id=service_type.id, title="Morning worship", start_date=date(2020, 1, 5),
            start_time=time(9), end_time=time(10), recurrence=RecurrenceInput(frequency="weekly", weekdays=["SU"]),
        ))
        yield service, series.id, actor
    engine.dispose()


def test_handover_stays_on_its_original_service(setup_handover):
    service, series_id, actor = setup_handover
    origin, next_ = date(2020, 1, 5), date(2020, 1, 12)
    response = Response()
    saved = save_handover(series_id, origin, HandoverInput(note="  Leave a pause.  "), response, service, actor)
    assert response.headers["cache-control"] == "private, no-store"
    assert saved.note == "Leave a pause."
    assert saved.can_edit and saved.previous is None

    later = read_handover(series_id, next_, Response(), service, actor)
    assert later.note == ""
    assert later.previous.note == "Leave a pause."
    assert later.previous.date == origin
    service.save_plan(series_id, origin, PlanInput(items=[{"item_type": "reading", "title": "Psalm"}]))
    duplicate_date = date(2020, 1, 19)
    copied = service.duplicate_occurrence(series_id, origin, DuplicateEvent(date=duplicate_date))
    duplicate = read_handover(copied.series_id, duplicate_date, Response(), service, actor)
    assert duplicate.note == ""
    assert duplicate.previous == later.previous
    assert service.get_plan(copied.series_id, duplicate_date).items[0].title == "Psalm"

    assert save_handover(series_id, origin, HandoverInput(), Response(), service, actor).note == ""
    assert read_handover(series_id, next_, Response(), service, actor).previous is None
    assert read_handover(copied.series_id, duplicate_date, Response(), service, actor).previous is None


def test_handover_cannot_be_written_before_or_when_cancelled(setup_handover):
    service, series_id, actor = setup_handover
    cancelled = date(2020, 1, 12)
    service.cancel_occurrence(series_id, cancelled, "Cancelled")
    future = date(2099, 12, 27)
    for day in (cancelled, future):
        assert not read_handover(series_id, day, Response(), service, actor).can_edit
        with pytest.raises(HTTPException) as exc_info:
            save_handover(series_id, day, HandoverInput(note="Nothing to save yet."), Response(), service, actor)
        assert exc_info.value.status_code == 409
    with pytest.raises(ValidationError):
        HandoverInput(note="a" * 2001)
