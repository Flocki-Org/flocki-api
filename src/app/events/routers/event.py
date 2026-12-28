from src.app.rosters import leading
from sqlalchemy import select
from src.app.rosters.service import with_roster_counts
from src.app.sermons.access import get_sermon_actor
import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, status
from starlette.responses import Response

from src.app.events.models.events import (
    CancelOccurrence,
    CancelRange,
    ServiceLeaderAssignment,
    ServiceLeaderPerson,
    ServiceLeaderRoster,
    CreateEvent,
    CreatedSeriesView,
    DuplicateEvent,
    EventTypeDetail,
    EventTypeInput,
    EventTypeUpdate,
    OccurrenceView,
    PlanInput,
    PlanItemView,
    PlanView,
    SeriesView,
    SongUsageDetail,
    SongUsageSummary,
    SongUsageView,
    TemplateInput,
    UpdateEventSeries,
    UpdateOccurrence,
)
from src.app.events.services.eventService import (
    EventService,
    EventTypeInUseException,
    InvalidEventException,
    NoEventTypeException,
    NoOccurrenceException,
    NoOrderOfServiceException,
    NoSeriesException,
)
from src.app.events.services.songUsageService import SongUsageService
from src.app.events.permissions import (
    forbid, grant_scopes, has_global, plan_capabilities, require_permission, require_plan,
    visible_occurrences, visible_series_ids,
)
from src.app.media.services.mediaService import MediaService
from src.app.utils.fileUtils import FileUtils
from src.app.access.group_scope import study_people
from src.app.events.ministry_links import ministry_series_filter
from src.app.events.models.database.models import EventSeries
from src.app.venues.models import Venue
from src.app.venues.service import venue_view

router = APIRouter(tags=["Events"])


def _check_home_venue_choice(db, actor, group_id, venue_id):
    if group_id is not None or venue_id is None or venue_id <= 0:
        return
    row = db.get(Venue, venue_id)
    if row and row.address_source == "person" and not (
        has_global(db, actor, "addresses.view") or row.person_id in study_people(db, actor.person_id)
    ):
        forbid()


def _with_home_address(db, actor, view):
    # The caller must already have proved event/plan access. The separate
    # address scope still governs the exact home address and person link.
    if view.venue is not None and view.venue.address_source == "person":
        row = db.get(Venue, view.venue.id)
        if row and (has_global(db, actor, "addresses.view") or row.person_id in study_people(db, actor.person_id)):
            view.venue = venue_view(db, row, read_home=True)
    return view


def _event_venue_group(db, series_id, payload):
    if "group_id" in payload.model_fields_set:
        return payload.group_id
    series = db.get(EventSeries, series_id)
    return series.group_id if series is not None else None


def _actor_id(current_user):
    return getattr(current_user, "id", None)


def _handle(callable_, *args, **kwargs):
    try:
        return callable_(*args, **kwargs)
    except (NoEventTypeException, NoSeriesException, NoOccurrenceException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except EventTypeInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except (InvalidEventException, NoOrderOfServiceException) as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


def _store_image(file: UploadFile, media_service: MediaService, description: str):
    if not (file.content_type or "").startswith("image/"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Upload an image file")
    return media_service.upload_image(file, FileUtils.new_upload_name(file), description)


# Event types


@router.get("/events/types", response_model=List[EventTypeDetail])
def list_event_types(include_inactive: bool = False, service: EventService = Depends(EventService),
                     current_user=Depends(get_sermon_actor)):
    db = service.dao.db
    if not has_global(db, current_user, "events.view"):
        if include_inactive or not grant_scopes(db, current_user, "services.view"):
            forbid()
    return service.list_types(include_inactive)


@router.post("/events/types", status_code=status.HTTP_201_CREATED, response_model=EventTypeDetail)
def create_event_type(payload: EventTypeInput, service: EventService = Depends(EventService),
                      current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.create")
    return _handle(service.create_type, payload)


@router.put("/events/types/{type_id}", response_model=EventTypeDetail)
def update_event_type(type_id: int, payload: EventTypeUpdate, service: EventService = Depends(EventService),
                      current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.update_type, type_id, payload)


@router.delete("/events/types/{type_id}")
def delete_event_type(type_id: int, service: EventService = Depends(EventService),
                      current_user=Depends(get_sermon_actor)):
    """Deactivates a type that events still use; deletes it otherwise."""
    require_permission(service.dao.db, current_user, "events.delete")
    result = _handle(service.delete_type, type_id)
    return result if result is not None else {"deleted": True}


# Calendar


@router.get("/events", response_model=List[OccurrenceView])
def list_events(
    start: datetime.date,
    end: datetime.date,
    type_id: Optional[List[int]] = Query(None),
    group_id: Optional[int] = None,
    department_id: Optional[int] = None,
    include_cancelled: bool = True,
    services_only: bool = False,
    service: EventService = Depends(EventService),
    current_user=Depends(get_sermon_actor),
):
    """Every occurrence from start to end inclusive (at most 400 days).
    `department_id` keeps series linked to that ministry by event type or group."""
    db = service.dao.db
    if not has_global(db, current_user, "events.view") and not grant_scopes(db, current_user, "services.view"):
        forbid()
    rows = _handle(service.list_occurrences, start, end, type_id, group_id, include_cancelled, services_only)
    if department_id is not None:
        belongs = ministry_series_filter(db, department_id)
        rows = [row for row in rows if belongs(row.event_type.id, row.group_id)]
    return with_roster_counts(db, visible_occurrences(db, current_user, rows))


@router.post("/events", status_code=status.HTTP_201_CREATED, response_model=CreatedSeriesView)
def create_event(payload: CreateEvent, service: EventService = Depends(EventService),
                 current_user=Depends(get_sermon_actor)):
    """Creates a once-off event, or a recurring series when `recurrence` is set."""
    require_permission(service.dao.db, current_user, "events.create")
    _check_home_venue_choice(service.dao.db, current_user, payload.group_id, payload.venue_id)
    return _handle(service.create, payload, _actor_id(current_user))


@router.get("/services/upcoming", response_model=List[OccurrenceView])
def upcoming_services(days: int = Query(28, ge=1, le=180), service: EventService = Depends(EventService),
                      current_user=Depends(get_sermon_actor)):
    """Upcoming events whose type has an order of service, with their planning state."""
    today = datetime.date.today()
    return _service_window(service, current_user, today, today + datetime.timedelta(days=days))


@router.get("/services/past", response_model=List[OccurrenceView])
def past_services(days: int = Query(28, ge=1, le=180), service: EventService = Depends(EventService),
                  current_user=Depends(get_sermon_actor)):
    """Previous calendar days, newest service first. Today stays in upcoming."""
    today = datetime.date.today()
    rows = _service_window(service, current_user, today - datetime.timedelta(days=days), today - datetime.timedelta(days=1))
    return list(reversed(rows))


def _service_window(service, current_user, start, end):
    if not grant_scopes(service.dao.db, current_user, "services.view"):
        forbid()
    rows = _handle(service.list_occurrences, start, end, None, None, True, True)
    visible = visible_occurrences(service.dao.db, current_user, rows, services_only=True)
    leading.annotate(service.dao.db, visible)
    return visible


# Series


@router.get("/events/series", response_model=List[SeriesView])
def list_series(type_id: Optional[int] = None, group_id: Optional[int] = None, include_archived: bool = False,
                department_id: Optional[int] = None,
                service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    """`department_id` keeps series linked to that ministry by event type or group."""
    rows = service.list_series(type_id, group_id, include_archived)
    db = service.dao.db
    if department_id is not None:
        belongs = ministry_series_filter(db, department_id)
        rows = [row for row in rows if belongs(row.event_type.id, row.group_id)]
    if has_global(db, current_user, "events.view"):
        return rows
    scopes = grant_scopes(db, current_user, "services.view")
    if not scopes:
        forbid()
    if "global" in scopes:
        return [row for row in rows if row.event_type.has_order_of_service]
    allowed_ids = visible_series_ids(db, current_user)
    return [row for row in rows if row.event_type.has_order_of_service and row.id in allowed_ids]


@router.get("/events/series/{series_id}", response_model=SeriesView)
def get_series(series_id: int, service: EventService = Depends(EventService),
               current_user=Depends(get_sermon_actor)):
    row = _handle(service.get_series, series_id)
    db = service.dao.db
    if not has_global(db, current_user, "events.view"):
        if not row.event_type.has_order_of_service or (
            "global" not in grant_scopes(db, current_user, "services.view")
            and row.id not in visible_series_ids(db, current_user)
        ):
            forbid()
    return _with_home_address(db, current_user, row)


@router.put("/events/series/{series_id}", response_model=SeriesView)
def update_series(series_id: int, payload: UpdateEventSeries, service: EventService = Depends(EventService),
                  current_user=Depends(get_sermon_actor)):
    """Changes every occurrence. Matching per-occurrence overrides are cleared."""
    require_permission(service.dao.db, current_user, "events.edit")
    db = service.dao.db
    if payload.venue_id is not None:
        _check_home_venue_choice(db, current_user, _event_venue_group(db, series_id, payload), payload.venue_id)
    return _handle(service.update_series, series_id, payload)


@router.delete("/events/series/{series_id}", response_model=SeriesView)
def archive_series(series_id: int, service: EventService = Depends(EventService),
                   current_user=Depends(get_sermon_actor)):
    """Archives the event. Saved orders of service are kept."""
    require_permission(service.dao.db, current_user, "events.delete")
    return _handle(service.archive_series, series_id)


@router.post("/events/series/{series_id}/restore", response_model=SeriesView)
def restore_series(series_id: int, service: EventService = Depends(EventService),
                   current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.restore_series, series_id)


@router.post("/events/series/{series_id}/image", response_model=SeriesView)
def upload_series_image(series_id: int, file: UploadFile, service: EventService = Depends(EventService),
                        media_service: MediaService = Depends(MediaService),
                        current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    _handle(service.get_series, series_id)
    image = _store_image(file, media_service, f"Image for event {series_id}")
    return _handle(service.set_series_image, series_id, image.id)


@router.delete("/events/series/{series_id}/image", response_model=SeriesView)
def remove_series_image(series_id: int, service: EventService = Depends(EventService),
                        current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.set_series_image, series_id, None)


@router.post("/events/series/{series_id}/duplicate", status_code=status.HTTP_201_CREATED, response_model=SeriesView)
def duplicate_series(series_id: int, payload: DuplicateEvent, service: EventService = Depends(EventService),
                     current_user=Depends(get_sermon_actor)):
    """Copies the whole series, schedule and order-of-service template included, to start on `date`."""
    require_permission(service.dao.db, current_user, "events.create")
    require_permission(service.dao.db, current_user, "events.view")
    series = _handle(service.get_series, series_id)
    if series.event_type.has_order_of_service:
        require_permission(service.dao.db, current_user, "service_templates.view")
        require_permission(service.dao.db, current_user, "service_templates.create")
    return _handle(service.duplicate_series, series_id, payload, _actor_id(current_user))


@router.post("/events/series/{series_id}/cancel-range", response_model=List[OccurrenceView])
def cancel_range(series_id: int, payload: CancelRange, service: EventService = Depends(EventService),
                 current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.cancel_range, series_id, payload)


@router.get("/events/series/{series_id}/template", response_model=List[PlanItemView])
def get_template(series_id: int, service: EventService = Depends(EventService),
                 current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "service_templates.view")
    return _handle(service.get_template, series_id)


@router.put("/events/series/{series_id}/template", response_model=List[PlanItemView])
def replace_template(series_id: int, payload: TemplateInput, service: EventService = Depends(EventService),
                     current_user=Depends(get_sermon_actor)):
    """The order of service that new occurrences start from."""
    require_permission(service.dao.db, current_user, "service_templates.edit")
    return _handle(service.replace_template, series_id, payload)


# Occurrences


@router.get("/events/occurrences/{series_id}/{original_date}", response_model=OccurrenceView)
def get_occurrence(series_id: int, original_date: datetime.date, service: EventService = Depends(EventService),
                   current_user=Depends(get_sermon_actor)):
    db = service.dao.db
    row = _handle(service.get_occurrence, series_id, original_date)
    visible = visible_occurrences(db, current_user, [row])
    if not visible:
        forbid()
    return _with_home_address(db, current_user, with_roster_counts(db, visible)[0])


@router.patch("/events/occurrences/{series_id}/{original_date}", response_model=OccurrenceView)
def update_occurrence(series_id: int, original_date: datetime.date, payload: UpdateOccurrence,
                      service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    """`scope` is 'this', 'following' (splits the series from this date) or 'all'."""
    require_permission(service.dao.db, current_user, "events.edit")
    db = service.dao.db
    if payload.venue_id is not None:
        _check_home_venue_choice(db, current_user, _event_venue_group(db, series_id, payload), payload.venue_id)
    return _handle(service.update_occurrence, series_id, original_date, payload)


@router.post("/events/occurrences/{series_id}/{original_date}/cancel", response_model=OccurrenceView)
def cancel_occurrence(series_id: int, original_date: datetime.date, payload: CancelOccurrence | None = None,
                      service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.cancel_occurrence, series_id, original_date, payload.reason if payload else None)


@router.post("/events/occurrences/{series_id}/{original_date}/restore", response_model=OccurrenceView)
def restore_occurrence(series_id: int, original_date: datetime.date, service: EventService = Depends(EventService),
                       current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.restore_occurrence, series_id, original_date)


@router.post("/events/occurrences/{series_id}/{original_date}/image", response_model=OccurrenceView)
def upload_occurrence_image(series_id: int, original_date: datetime.date, file: UploadFile,
                            service: EventService = Depends(EventService),
                            media_service: MediaService = Depends(MediaService),
                            current_user=Depends(get_sermon_actor)):
    require_permission(service.dao.db, current_user, "events.edit")
    _handle(service.get_occurrence, series_id, original_date)
    image = _store_image(file, media_service, f"Image for event {series_id} on {original_date.isoformat()}")
    return _handle(service.set_occurrence_image, series_id, original_date, image.id)


@router.delete("/events/occurrences/{series_id}/{original_date}/image", response_model=OccurrenceView)
def remove_occurrence_image(series_id: int, original_date: datetime.date, service: EventService = Depends(EventService),
                            current_user=Depends(get_sermon_actor)):
    """Falls back to the series image."""
    require_permission(service.dao.db, current_user, "events.edit")
    return _handle(service.set_occurrence_image, series_id, original_date, None)


@router.post("/events/occurrences/{series_id}/{original_date}/duplicate", status_code=status.HTTP_201_CREATED,
             response_model=OccurrenceView)
def duplicate_occurrence(series_id: int, original_date: datetime.date, payload: DuplicateEvent,
                         service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    """Copies this date into a new once-off event, for example next year's Good Friday."""
    require_permission(service.dao.db, current_user, "events.create")
    require_permission(service.dao.db, current_user, "events.view")
    source = _handle(service.get_occurrence, series_id, original_date)
    if source.event_type.has_order_of_service:
        plan = _handle(service.get_plan, series_id, original_date)
        require_plan(service.dao.db, current_user, plan)
        require_permission(service.dao.db, current_user, "service_templates.create")
        require_permission(service.dao.db, current_user, "service_templates.view")
    return _handle(service.duplicate_occurrence, series_id, original_date, payload, _actor_id(current_user))


@router.get("/services/service-leaders", response_model=ServiceLeaderRoster)
def service_leader_roster(service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    db = service.dao.db
    department = leading.ministry(db)
    if not department or not leading.can_assign(db, current_user, department.id):
        forbid()
    from src.app.people.models.database.models import Person
    people = db.scalars(select(Person).where(Person.id.in_(leading.member_ids(department.id)))
                        .order_by(Person.first_name, Person.last_name, Person.id))
    return ServiceLeaderRoster(members=[service._service_leader_person(p) for p in people])


@router.put("/events/occurrences/{series_id}/{original_date}/service-leader", response_model=Optional[ServiceLeaderPerson])
def assign_service_leader(series_id: int, original_date: datetime.date, payload: ServiceLeaderAssignment,
                          service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    db = service.dao.db
    department = leading.ministry(db, lock=True)
    if not department or not leading.can_assign(db, current_user, department.id):
        forbid()
    require_plan(db, current_user, _handle(service.get_plan, series_id, original_date))
    if department.roster_enabled:
        from src.app.rosters.router import require_roster
        require_roster(db, current_user, department.id, write=True)
    return _handle(leading.change, service, department, series_id, original_date, payload)


@router.post("/events/occurrences/{series_id}/{original_date}/service-leader/confirm")
def confirm_leader(series_id: int, original_date: datetime.date, payload: ServiceLeaderAssignment,
                   service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    db = service.dao.db
    from src.app.sermons.service import lock_occurrence
    existing = service.dao.get_occurrence(series_id, original_date)
    if not existing:
        raise HTTPException(404, "Service not found")
    occ = lock_occurrence(db, existing)
    plan = service.get_plan(series_id, original_date)
    require_plan(db, current_user, plan, "services.edit")
    require_plan(db, current_user, plan, "services.finalise")
    if (not occ.leader_review or occ.service_leader_id != payload.person_id
            or occ.service_leader_slot_id != payload.slot_id or plan.leader_reply in ("declined", "unavailable")):
        raise HTTPException(409, "Review the latest leader first")
    occ.leader_review = False
    occ.final_leader_id = occ.service_leader_id
    db.commit()
    return {"confirmed": True}


@router.get("/events/occurrences/{series_id}/{original_date}/plan", response_model=PlanView)
def get_plan(series_id: int, original_date: datetime.date, service: EventService = Depends(EventService),
             current_user=Depends(get_sermon_actor)):
    """The order of service. Until it is saved, this is a preview of the series template."""
    db = service.dao.db
    plan = _handle(service.get_plan, series_id, original_date)
    require_plan(db, current_user, plan)
    return plan_capabilities(db, current_user, plan)


@router.put("/events/occurrences/{series_id}/{original_date}/plan", response_model=PlanView)
def save_plan(series_id: int, original_date: datetime.date, payload: PlanInput,
              service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    plan = _handle(service.save_plan, series_id, original_date, payload, current_user, authorize=True)
    return plan_capabilities(service.dao.db, current_user, plan)


@router.post("/events/occurrences/{series_id}/{original_date}/plan/coverage/{ministry_id}", response_model=PlanView)
def request_plan_coverage(series_id: int, original_date: datetime.date, ministry_id: int,
                          service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    from src.app.rosters.coverage_requests import request_coverage
    plan = _handle(request_coverage, service, current_user, series_id, original_date, ministry_id)
    return plan_capabilities(service.dao.db, current_user, plan)


@router.delete("/events/occurrences/{series_id}/{original_date}/plan", response_model=PlanView)
def reset_plan(series_id: int, original_date: datetime.date, service: EventService = Depends(EventService),
               current_user=Depends(get_sermon_actor)):
    """Discards this date's order of service so it starts from the template again."""
    db = service.dao.db
    require_permission(db, current_user, "services.view")
    require_permission(db, current_user, "services.delete")
    plan = _handle(service.reset_plan, series_id, original_date, actor=current_user, authorize=True)
    return plan_capabilities(db, current_user, plan)


# Song usage


@router.get("/songs/usage", response_model=List[SongUsageView])
def song_usage(start: datetime.date, end: datetime.date, limit: Optional[int] = Query(None, ge=1, le=500),
               usage_service: SongUsageService = Depends(SongUsageService),
               current_user=Depends(get_sermon_actor)):
    require_permission(usage_service.dao.db, current_user, "song_usage.view")
    return usage_service.usage(start, end, limit)


@router.get("/songs/usage-summaries", response_model=List[SongUsageSummary])
def song_usage_summaries(song_ids: List[int] = Query(..., min_length=1, max_length=100),
                         before: datetime.date | None = None,
                         usage_service: SongUsageService = Depends(SongUsageService),
                         current_user=Depends(get_sermon_actor)):
    """Finalized history before the cutoff, plus the next non-cancelled saved plan after today."""
    require_permission(usage_service.dao.db, current_user, "song_usage.view")
    return usage_service.summaries(song_ids, before=before)


@router.get("/songs/ccli-report")
def ccli_report(start: datetime.date, end: datetime.date, usage_service: SongUsageService = Depends(SongUsageService),
                current_user=Depends(get_sermon_actor)):
    """CSV of songs used from start to end with CCLI numbers, for CCLI reporting."""
    require_permission(usage_service.dao.db, current_user, "song_usage.export")
    body = usage_service.ccli_csv(start, end)
    filename = f"ccli-report-{start.isoformat()}-to-{end.isoformat()}.csv"
    return Response(content=body, media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/song/{song_id}/usage", response_model=SongUsageDetail)
def song_usage_detail(song_id: int, usage_service: SongUsageService = Depends(SongUsageService),
                      current_user=Depends(get_sermon_actor)):
    require_permission(usage_service.dao.db, current_user, "song_usage.view")
    return usage_service.detail(song_id)


@router.get("/services/service-leaders/migration")
def preview_leaders(service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    from src.app.access.service import require_group_admin
    db = service.dao.db
    require_group_admin(db, current_user)
    department = leading.ministry(db)
    if not department:
        raise HTTPException(404, "Create the Service Leading ministry first")
    data = leading.legacy_preview(db, department)
    return {**data, "revision": leading.fingerprint(data)}


@router.post("/services/service-leaders/migration")
def migrate_leaders(revision: str, service: EventService = Depends(EventService), current_user=Depends(get_sermon_actor)):
    from src.app.access.service import require_group_admin, lock_access_changes
    db = service.dao.db
    lock_access_changes(db)
    require_group_admin(db, current_user)
    department = leading.ministry(db, lock=True)
    if not department:
        raise HTTPException(404, "Create the Service Leading ministry first")
    return _handle(leading.import_legacy, service, department, revision)
