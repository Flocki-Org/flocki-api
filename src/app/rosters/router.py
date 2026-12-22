from datetime import date, time, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, select, tuple_

from src.app.access.ministry import roster_ids
from src.app.access.service import is_superadmin, scopes_for
from src.app.departments.ministry_types import CORPORATE_READING
from src.app.departments.models.database.models import Department
from src.app.events.models.events import PlanView
from src.app.events.permissions import plan_capabilities, require_plan
from src.app.events.routers.event import _handle
from src.app.events.services.eventService import EventService
from src.app.groups.models.database.models import Group
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment
from src.app.rosters import leading, replies, lineups, records, models as m
from src.app.events.ministry_links import ministry_series_filter, ministry_type_ids
from src.app.events.models.database.models import EventType
from src.app.departments.organisation import group_members
from src.app.departments.ministry_types import SERVICE_LEADING
from src.app.rosters.service import ministry_groups, rosterable_groups, personal_response
from src.app.sermons.service import lock_occurrence
from src.app.users.routers.login import get_current_user

router = APIRouter(prefix="/ministry-rosters", tags=["Ministry rosters"])


def _global(db, actor, permission):
    return "global" in scopes_for(db, actor.person_id, permission, user_id=getattr(actor, "user_id", None) or getattr(actor, "id", None))


def require_roster(db, actor, department_id, *, write=False):
    department = db.get(Department, department_id)
    if not department or not department.active:
        raise HTTPException(404, "Ministry not found")
    editor = (is_superadmin(db, actor.person_id) or _global(db, actor, "departments.edit")
              or department_id in roster_ids(db, actor.person_id, write=True))
    if not editor and (write or (not _global(db, actor, "departments.view") and department_id not in roster_ids(db, actor.person_id))):
        raise HTTPException(403, "You do not have access to this ministry roster")
    if not department.roster_enabled:
        raise HTTPException(404, "Roster is disabled for this ministry")
    return department, editor


def ministry_people(department_id):
    from src.app.departments.organisation import member_ids
    return select(Person).where(Person.id.in_(member_ids(department_id))).order_by(Person.first_name, Person.last_name, Person.id)


def display(person):
    return " ".join(part for part in (person.first_name, person.last_name) if part)


class DutyInput(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    service_series_id: int | None = Field(None, gt=0)
    service_original_date: date | None = None
    duty_date: date | None = None
    start_time: time | None = None
    person_id: int | None = Field(None, gt=0)
    group_id: int | None = Field(None, gt=0)
    plan_item_kind: Literal["reading"] | None = None

    @model_validator(mode="after")
    def validate_duty(self):
        self.label = self.label.strip()
        linked = self.service_series_id is not None and self.service_original_date is not None
        standalone = self.duty_date is not None and self.service_series_id is None and self.service_original_date is None
        if not self.label or not (linked and self.duty_date is None or standalone):
            raise ValueError("Enter a duty name and choose a service or a standalone date")
        if (self.person_id is None) == (self.group_id is None):
            raise ValueError("Choose one person or one team")
        if self.plan_item_kind and (not linked or not self.person_id):
            raise ValueError("A linked reading must have a service and an individual reader")
        return self


class DutyChange(DutyInput):
    revision: int = Field(gt=0)


class SlotVersion(BaseModel):
    id: int = Field(gt=0)
    revision: int = Field(gt=0)


class Batch(BaseModel):
    slots: list[SlotVersion] = Field(min_length=1, max_length=400)


def view(db, row, *, editor=False, hide_reply=False, away=()):
    answer = "withdrawn" if row.purpose and row.response == "withdrawn" else personal_response(row)
    if hide_reply:
        answer = None
    assignee = db.get(Person if row.person_id else Group, row.person_id or row.group_id)
    return {**{key: getattr(row, key) for key in DutyInput.model_fields}, "id": row.id,
            "department_id": row.department_id, "state": row.state, "revision": row.revision,
            "reply_hidden": hide_reply, "response": answer, "response_source": "assignee" if answer else None,
            "delivery": replies.delivery_status(row, row.person_id) if editor and row.person_id else None,
            "unavailable": editor and row.person_id in away,
            "team_replies": replies.team_replies(db, row, away) if editor and row.group_id and row.state == "published" else [],
            "assignee_name": display(assignee) if row.person_id else assignee.name}


def relevant(service, department, event):
    if department.ministry_key in (SERVICE_LEADING, CORPORATE_READING, "preaching"):
        return event.event_type.has_order_of_service
    linked = ministry_series_filter(service.dao.db, department.id)
    return linked(event.event_type.id, event.group_id) or (
        event.event_type.has_order_of_service and not ministry_type_ids(service.dao.db, department.id))


def valid_choice(service, department, payload):
    db = service.dao.db
    if department.ministry_key == SERVICE_LEADING:
        leading.check(db, department, payload)
    if payload.plan_item_kind == "reading" and department.ministry_key != CORPORATE_READING:
        raise HTTPException(422, "Only the Corporate Bible Reading ministry can link reader assignments to a plan")
    if payload.person_id and not db.scalar(ministry_people(department.id).where(Person.id == payload.person_id)):
        raise HTTPException(422, "Choose an active member of this ministry")
    if payload.group_id and payload.service_series_id and db.scalar(select(DutyAssignment.id).where(
            DutyAssignment.department_id == department.id, DutyAssignment.purpose == "lineup",
            DutyAssignment.state != "cancelled", DutyAssignment.service_series_id == payload.service_series_id,
            DutyAssignment.service_original_date == payload.service_original_date)):
        raise HTTPException(409, "Edit the existing team line-up for this event")
    if payload.group_id and not db.scalar(rosterable_groups(department.id).where(Group.id == payload.group_id)):
        raise HTTPException(422, "Choose an active team enabled for rostering in this ministry")
    if payload.service_series_id:
        service_view = _handle(service.get_occurrence, payload.service_series_id, payload.service_original_date)
        if service_view.status == "cancelled" or not relevant(service, department, service_view):
            raise HTTPException(422, "Choose an active service")


def lock_slot(db, department_id, slot_id, revision):
    row = db.scalar(select(DutyAssignment).where(
        DutyAssignment.department_id == department_id, DutyAssignment.id == slot_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Assignment not found")
    if row.purpose in ("lineup", "position"):
        raise HTTPException(409, "Use the team line-up to change this assignment")
    if row.revision != revision:
        raise HTTPException(409, "The roster changed. Reload and try again.")
    return row


class Answer(BaseModel):
    response: replies.Choice
    date: date
    time: time | None


class PersonalAnswer(Answer):
    revision: int = Field(gt=0)


class Invitation(BaseModel):
    token: str = Field(pattern=r"^[A-Za-z0-9_-]{43}$")


class InvitationAnswer(Invitation, Answer):
    pass


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


@router.get("/mine", dependencies=[Depends(private)])
def mine(offset: int = Query(0, ge=0, le=3650), actor=Depends(get_current_user),
         service: EventService = Depends(EventService)):
    return replies.my_assignments(service, actor, offset)


@router.post("/mine/{slot_id}", dependencies=[Depends(private)])
def answer(slot_id: int, payload: PersonalAnswer, actor=Depends(get_current_user),
           service: EventService = Depends(EventService)):
    return replies.signed_in_reply(service, actor, slot_id, payload)


@router.post("/invitation/preview", dependencies=[Depends(private)])
def preview(payload: Invitation, service: EventService = Depends(EventService)):
    return replies.invitation(service, payload)


@router.post("/invitation/reply", dependencies=[Depends(private)])
def confirm(payload: InvitationAnswer, service: EventService = Depends(EventService)):
    return replies.invitation(service, payload, save=True)


@router.get("/{department_id}")
def roster(department_id: int, start: date, end: date, actor=Depends(get_current_user),
           service: EventService = Depends(EventService)):
    db = service.dao.db
    department, editor = require_roster(db, actor, department_id)
    events = _handle(service.list_occurrences, start, end)
    linked = ministry_series_filter(db, department_id)
    types = ministry_type_ids(db, department_id)
    existing = set(db.execute(select(DutyAssignment.service_series_id, DutyAssignment.service_original_date).where(
        DutyAssignment.department_id == department_id, DutyAssignment.state != "cancelled",
        DutyAssignment.service_series_id.in_({e.series_id for e in events}))).all())
    planner = department.ministry_key in (SERVICE_LEADING, CORPORATE_READING, "preaching")
    services = [e for e in events if (e.series_id, e.original_date) in existing or
                (e.event_type.has_order_of_service and (planner or not types)) or
                (not planner and linked(e.event_type.id, e.group_id))]
    keys = {(row.series_id, row.original_date) for row in services if row.status != "cancelled"}
    # Include moved services by their stable original dates; filter by the current calendar window.
    service_filter = tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(sorted(keys))
    slots = db.scalars(select(DutyAssignment).where(
        DutyAssignment.department_id == department_id,
        or_(DutyAssignment.duty_date.between(start, end), service_filter),
    ).order_by(DutyAssignment.id)).all()
    people = {member.id: display(member) for member in db.scalars(ministry_people(department_id))} if editor else {}
    event_map = {(e.series_id, e.original_date): e for e in services}
    periods = list(db.scalars(select(m.RosterAbsence).where(
        m.RosterAbsence.person_id.in_(list(people)), m.RosterAbsence.finish > datetime.combine(start, time.min),
        m.RosterAbsence.start <= datetime.combine(end, time.max)))) if editor else []

    def away(row):
        return lineups.absent_people(db, row, people, periods, event_map.get(
            (row.service_series_id, row.service_original_date)))

    parents = [r for r in slots if r.purpose == "lineup" and r.state != "cancelled"]
    slots = [r for r in slots if r.purpose != "lineup" and (not editor or r.purpose != "position")]
    return {
        "event_types": [dict(id=t.id, name=t.name) for t in db.scalars(
            select(EventType).where(EventType.id.in_(types)).order_by(EventType.name))] if editor else [],
        "settings": lineups.settings(db, department_id) if editor else None,
        "lineups": [lineups.describe(db, r, people, away(r)) for r in parents] if editor else [],
        "ministry_name": department.name, "ministry_type": department.ministry_key, "can_edit": editor,
        "services": [{"event_type": row.event_type.id, "series_id": row.series_id, "original_date": row.original_date,
                      "date": row.date, "time": row.start_time, "title": row.title, "status": row.status}
                     for row in services],
        "people": [{"id": member.id, "name": display(member)} for member in db.scalars(
            ministry_people(department_id))] if editor else [],
        "teams": [] if department.ministry_key == SERVICE_LEADING else [{"id": team.id, "name": team.name, "rosterable": team.rosterable, "members": list(db.scalars(group_members(team.id)))} for team in db.scalars(
            select(Group).where(Group.id.in_(ministry_groups(department_id))).order_by(Group.name))] if editor else [],
        "slots": [view(db, row, editor=editor, away=away(row), hide_reply=not editor and row.person_id != actor.person_id) for row in slots if editor or row.state == "published"],
    }


class ReaderReplacement(BaseModel):
    revision: int = Field(gt=0)
    person_id: int = Field(gt=0)


def _service_reader_context(service, actor, series_id, original_date, item_id, slot_id, *, lock=False):
    """Service editors may change this linked reading, not the wider ministry roster."""
    db = service.dao.db
    plan = _handle(service.get_plan, series_id, original_date)
    require_plan(db, actor, plan)
    require_plan(db, actor, plan, "services.edit")
    if plan.status == "final":
        require_plan(db, actor, plan, "services.finalise")
    if not plan.initialised or plan.occurrence.status == "cancelled":
        raise HTTPException(409, "Choose a saved reading on an active service")

    slot_query = select(DutyAssignment).join(Department).where(
        DutyAssignment.id == slot_id, DutyAssignment.service_series_id == series_id,
        DutyAssignment.service_original_date == original_date, DutyAssignment.plan_item_kind == "reading",
        DutyAssignment.state == "published",
        Department.active.is_(True), Department.roster_enabled.is_(True),
        Department.ministry_key == CORPORATE_READING,
    )
    if lock:
        # Match roster publishing's lock order: assignment, then occurrence.
        slot_query = slot_query.with_for_update(of=DutyAssignment).execution_options(populate_existing=True)
    slot = db.scalar(slot_query)
    if not slot or not slot.person_id:
        raise HTTPException(409, "This rostered reading is no longer available")
    occurrence = service.dao.get_occurrence(series_id, original_date)
    if occurrence is None:
        raise HTTPException(409, "The service changed. Reload and try again.")
    if lock:
        occurrence = lock_occurrence(db, occurrence)
    series = service.dao.get_series(series_id)
    if not occurrence or not occurrence.plan_initialised or occurrence.status == "cancelled" or series.archived_at:
        raise HTTPException(409, "The service changed. Reload and try again.")
    plan = service._plan_view(series, original_date, occurrence)
    require_plan(db, actor, plan)
    require_plan(db, actor, plan, "services.edit")
    if plan.status == "final":
        require_plan(db, actor, plan, "services.finalise")
    linked = next((item for item in plan.items if item.id == item_id and item.item_type == "corporate_reading"
                   and item.roster_assignment_id == slot.id and not item.assigned_group_id), None)
    if linked is None:
        raise HTTPException(409, "This reading is no longer linked to that roster slot. Reload the plan.")
    return series, occurrence, plan, slot


@router.get("/service-reading/{series_id}/{original_date}/{item_id}/{slot_id}/readers")
def service_reader_options(series_id: int, original_date: date, item_id: int, slot_id: int,
                           actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    _, _, _, slot = _service_reader_context(service, actor, series_id, original_date, item_id, slot_id)
    members = service.dao.db.scalars(ministry_people(slot.department_id))
    return {"revision": slot.revision, "people": [{"id": member.id, "name": display(member)} for member in members]}


@router.put("/service-reading/{series_id}/{original_date}/{item_id}/{slot_id}/reader", response_model=PlanView)
def replace_service_reader(series_id: int, original_date: date, item_id: int, slot_id: int, payload: ReaderReplacement,
                           actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    series, occurrence, current, slot = _service_reader_context(
        service, actor, series_id, original_date, item_id, slot_id, lock=True,
    )
    db = service.dao.db
    if slot.revision != payload.revision:
        raise HTTPException(409, "The roster changed. Reload and try again.")
    member = db.scalar(ministry_people(slot.department_id).where(Person.id == payload.person_id))
    if not member:
        raise HTTPException(422, "Choose an active reader from this ministry")

    from src.app.notifications.service import final_digest, final_notice
    previous = occurrence.notification_final_digest or final_digest(
        service._plan_view(series, original_date, occurrence, fill_reader=False)
    ) if current.status == "final" else None
    item = next(item for item in service.dao.occurrence_items(occurrence.id) if item.id == item_id)
    if slot.person_id != member.id:
        slot.person_id = member.id
        slot.revision += 1
        replies.publish_duty(db, slot)
    if item.person_id != member.id:
        item.assignment_response = None
    item.person_id = member.id
    item.person = member
    item.person_name = None
    item.roster_assignment_id = slot.id
    db.flush()
    result = service._plan_view(series, original_date, occurrence)
    if current.status == "final":
        final_notice(db, occurrence, previous, result)
    db.commit()
    return plan_capabilities(db, actor, result)


@router.post("/{department_id}/assignments", status_code=201)
def create_slot(department_id: int, payload: DutyInput, actor=Depends(get_current_user),
                service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.scalar(select(Department).where(Department.id == department_id).with_for_update())
    valid_choice(service, department, payload)
    row = DutyAssignment(department_id=department_id, **payload.model_dump())
    if department.ministry_key == SERVICE_LEADING:
        if any(leading.lookup(db, row.service_series_id, row.service_original_date, state) for state in ("published", "draft")):
            raise HTTPException(409, "Edit the existing leader for this service")
        row.purpose = leading.PURPOSE
    db.add(row)
    db.flush()
    records.log(db,row,"Created draft")
    db.commit()
    return view(db, row)


@router.put("/{department_id}/assignments/{slot_id}")
def edit_slot(department_id: int, slot_id: int, payload: DutyChange, actor=Depends(get_current_user),
              service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.scalar(select(Department).where(Department.id == department_id).with_for_update())
    row = lock_slot(db, department_id, slot_id, payload.revision)
    if row.state == "cancelled":
        raise HTTPException(409, "This assignment was cancelled")
    valid_choice(service, department, payload)
    changes = payload.model_dump(exclude={"revision"})
    if department.ministry_key == SERVICE_LEADING:
        if (row.service_series_id, row.service_original_date) != (payload.service_series_id, payload.service_original_date):
            raise HTTPException(409, "Cancel the old assignment before moving it to another service")
        if row.state == "published":
            if leading.lookup(db, row.service_series_id, row.service_original_date, "draft"):
                raise HTTPException(409, "Edit the draft replacement instead")
            if row.person_id == payload.person_id and row.response != "withdrawn":
                raise HTTPException(409, "Choose a different leader")
            replacement = DutyAssignment(department_id=department.id, purpose=leading.PURPOSE,
                                         replaces_id=row.id, **changes)
            db.add(replacement)
            db.commit()
            return view(db, replacement)
    if row.state == "published" and any(getattr(row, key) != value for key, value in changes.items()):
        row.state = "draft"
        replies.clear_invitations(db, row)
    records.log(db,row,"Edited assignment")
    for key, value in changes.items():
        setattr(row, key, value)
    row.revision += 1
    db.commit()
    return view(db, row, editor=True)


@router.post("/{department_id}/publish")
def publish(department_id: int, payload: Batch, actor=Depends(get_current_user),
            service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    if not department.active or not department.roster_enabled:
        raise HTTPException(409, "The roster has been disabled")
    if len({slot.id for slot in payload.slots}) != len(payload.slots):
        raise HTTPException(422, "Each assignment can only appear once")
    rows = [lock_slot(db, department_id, slot.id, slot.revision) for slot in sorted(payload.slots, key=lambda item: item.id)]
    for row in rows:
        if row.state != "draft":
            raise HTTPException(409, "Only draft assignments can be published")
        valid_choice(service, department, DutyInput(**{key: getattr(row, key) for key in DutyInput.model_fields}))
        if department.ministry_key == SERVICE_LEADING:
            leading.publish(service, row)
        else:
            replies.publish_duty(db, row)
        row.revision += 1
    db.flush()
    services = {(row.service_series_id, row.service_original_date) for row in rows
                if row.plan_item_kind == "reading" and row.service_series_id and row.service_original_date}
    for series_id, original_date in sorted(services):
        service.fill_published_reader(series_id, original_date)
    db.commit()
    return [view(db, row, editor=True) for row in rows]


@router.post("/{department_id}/assignments/{slot_id}/cancel")
def cancel_slot(department_id: int, slot_id: int, payload: SlotVersion, actor=Depends(get_current_user),
                service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    if slot_id != payload.id:
        raise HTTPException(422, "Assignment does not match")
    row = lock_slot(db, department_id, slot_id, payload.revision)
    if row.purpose == leading.PURPOSE:
        if row.state == "published" and leading.lookup(db, row.service_series_id, row.service_original_date, "draft"):
            raise HTTPException(409, "Cancel the draft replacement first")
        leading.retire(db, row)
        leading.reconcile(db, row)
    else:
        records.log(db,row,"Cancelled")
        replies.clear_invitations(db, row)
        row.state = "cancelled"
        row.revision += 1
    db.commit()
    return view(db, row, editor=True)


@router.get("/calendar/duties")
def calendar_duties(start: date, end: date, actor=Depends(get_current_user),
                    service: EventService = Depends(EventService)):
    if not 0 <= (end - start).days <= 400:
        raise HTTPException(422, "Choose a date range of at most 400 days")
    db = service.dao.db
    allowed = is_superadmin(db, actor.person_id) or _global(db, actor, "events.view")
    if not allowed and not scopes_for(db, actor.person_id, "services.view", user_id=getattr(actor, "user_id", None) or getattr(actor, "id", None)):
        raise HTTPException(403, "Calendar access required")
    query = select(DutyAssignment, Department.name).join(Department).where(
        DutyAssignment.state == "published", DutyAssignment.duty_date.between(start, end), Department.active.is_(True),
        Department.roster_enabled.is_(True),
    ).order_by(DutyAssignment.duty_date, DutyAssignment.start_time, DutyAssignment.id)
    if not allowed:
        from src.app.departments.organisation import group_ids
        active_teams = group_ids(actor.person_id)
        query = query.where(or_(DutyAssignment.person_id == actor.person_id if actor.person_id else False,
                                DutyAssignment.group_id.in_(active_teams)))
    return [{**view(db, row), "ministry": ministry} for row, ministry in db.execute(query)]


@router.get("")
def accessible_rosters(actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = service.dao.db
    all_visible = (is_superadmin(db, actor.person_id) or _global(db, actor, "departments.view")
                   or _global(db, actor, "departments.edit"))
    query = select(Department).where(Department.active.is_(True), Department.roster_enabled.is_(True)).order_by(Department.name, Department.id)
    if not all_visible:
        if not actor.person_id:
            return []
        managed_ids = roster_ids(db, actor.person_id)
        query = query.where(Department.id.in_(managed_ids))
    return [{"id": row.id, "name": row.name, "ministry_type": row.ministry_key} for row in db.scalars(query)]


class QuickReading(BaseModel):
    service_series_id: int = Field(gt=0)
    service_original_date: date
    person_id: int = Field(gt=0)


class QuickReadings(BaseModel):
    readings: list[QuickReading] = Field(min_length=1, max_length=100)


class QuickAssignments(BaseModel):
    assignments: list[DutyInput] = Field(min_length=1, max_length=100)


def save_quick_assignments(service, department, assignments):
    """Fill open roster dates only. Reject the whole batch if any row is invalid."""
    db = service.dao.db
    # Share the ministry lock with manual creates/edits and legacy Quick Entry.
    db.refresh(department, with_for_update=True)
    if not department.active or not department.roster_enabled:
        raise HTTPException(404, "Roster is disabled for this ministry")
    reading = department.ministry_key == CORPORATE_READING
    services = [(row.service_series_id, row.service_original_date) for row in assignments if row.service_series_id]
    dates = [row.duty_date for row in assignments if row.duty_date]
    if len(set(services)) != len(services) or len(set(dates)) != len(dates):
        raise HTTPException(422, "Enter only one assignment per service or standalone date in Quick Entry")

    linked = tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(services)
    if reading:
        # A separate non-reading service duty should not block the corporate reader.
        linked = linked & (DutyAssignment.plan_item_kind == "reading")
    if db.scalar(select(DutyAssignment.id).where(
        DutyAssignment.department_id == department.id, DutyAssignment.state != "cancelled",
        or_(linked, DutyAssignment.duty_date.in_(dates)),
    ).limit(1)):
        raise HTTPException(409, "One of these dates already has an assignment. Nothing was saved. Reload the roster to see the latest assignments.")

    member_ids = {person.id for person in db.scalars(ministry_people(department.id))}
    group_ids = set(db.scalars(rosterable_groups(department.id)))
    rows = []
    for assignment in assignments:
        data = assignment.model_dump()
        # The ministry type, not the caller, controls service plan linking.
        data["plan_item_kind"] = None
        if department.ministry_key == SERVICE_LEADING:
            leading.check(db, department, assignment)
            data.update(purpose=leading.PURPOSE, label="Lead service")
        if assignment.person_id and assignment.person_id not in member_ids:
            raise HTTPException(422, "Choose active members of this ministry. Nothing was saved.")
        if assignment.group_id and assignment.group_id not in group_ids:
            raise HTTPException(422, "Choose active teams enabled for rostering in this ministry. Nothing was saved.")
        if assignment.service_series_id:
            if reading:
                if not assignment.person_id:
                    raise HTTPException(422, "Choose an individual for Corporate Bible Reading.")
                data["plan_item_kind"] = "reading"
                data["label"] = "Corporate Scripture reading"
            scheduled = _handle(service.get_occurrence, assignment.service_series_id, assignment.service_original_date)
            if scheduled.status == "cancelled" or not relevant(service, department, scheduled):
                raise HTTPException(422, "One of these services is no longer available. Nothing was saved.")
        rows.append(DutyAssignment(department_id=department.id, **data))
    db.add_all(rows)
    db.commit()
    return [view(db, row) for row in rows]


@router.post("/{department_id}/quick-assignments", status_code=201)
def create_quick_assignments(department_id: int, payload: QuickAssignments, actor=Depends(get_current_user),
                             service: EventService = Depends(EventService)):
    department, _ = require_roster(service.dao.db, actor, department_id, write=True)
    return save_quick_assignments(service, department, payload.assignments)


@router.post("/{department_id}/quick-readings", status_code=201)
def create_readings(department_id: int, payload: QuickReadings, actor=Depends(get_current_user),
                    service: EventService = Depends(EventService)):
    """Keep older web clients working during rollout."""
    department, _ = require_roster(service.dao.db, actor, department_id, write=True)
    if department.ministry_key != CORPORATE_READING:
        raise HTTPException(422, "Quick entry for readers belongs to the Corporate Bible Reading ministry")
    return save_quick_assignments(service, department, [
        DutyInput(label="Corporate Scripture reading", **reading.model_dump()) for reading in payload.readings
    ])


@router.put("/{department_id}/settings")
def configure_roster(department_id: int, payload: lineups.Settings, actor=Depends(get_current_user),
                     service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    return lineups.configure(db, department_id, payload)


@router.put("/{department_id}/lineups/{series_id}/{day}")
def save_lineup(department_id: int, series_id: int, day: date, payload: lineups.Change,
                actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    return save_change(service, department, series_id, day, payload)


def save_change(service, department, series_id, day, payload, commit=True):
    db = service.dao.db
    department_id = department.id
    event = _handle(service.get_occurrence, series_id, day)
    if (department.ministry_key in (SERVICE_LEADING, CORPORATE_READING, 'preaching')
            or event.status == 'cancelled' or not relevant(service, department, event)):
        raise HTTPException(422, "Choose an active event for this ministry")
    if payload.publish:
        risks = lineups.conflicts(service, event, department_id)
        selected = {s.person_id for s in payload.seats}
        if selected.intersection(risks["absent"]):
            raise HTTPException(409, "Someone is unavailable. Check the team before publishing.")
        if selected.intersection(risks["busy"]) - set(payload.acknowledged):
            raise HTTPException(409, "Review the scheduling conflicts before publishing.")
    return lineups.apply(db, department_id, series_id, day, payload, commit=commit)


@router.get("/events/{series_id}/{day}/staffing")
def staffing(series_id: int, day: date, actor=Depends(get_current_user),
             service: EventService = Depends(EventService)):
    """Report published staffing within the caller's existing roster visibility."""
    db = service.dao.db
    event = _handle(service.get_occurrence, series_id, day)
    if event.status == "cancelled":
        return []
    result = []
    for ministry in accessible_rosters(actor, service):
        mid = ministry["id"]
        rules = list(db.scalars(select(m.Requirement).filter_by(ministry_id=mid,event_type=event.event_type.id)
            .where(or_(m.Requirement.series.is_(None), m.Requirement.series == series_id),
                   or_(m.Requirement.day.is_(None), m.Requirement.day == day))))
        counts = {}
        for rule in sorted(rules, key=lambda r: (r.series is not None, r.day is not None)):
            counts[rule.duty.strip().casefold()] = dict(label=rule.duty, needed=rule.count, assigned=0,
                confirmed=0, names=[], source="date" if rule.day else "series" if rule.series else "default")
        rows = db.scalars(select(DutyAssignment).filter_by(
            department_id=mid, service_series_id=series_id, service_original_date=day, state="published")).all()
        if not rows and not counts:
            continue
        members = {p.id:display(p) for p in db.scalars(ministry_people(mid))}
        teams = set(db.scalars(ministry_groups(mid)))
        start, finish = lineups.interval(event)
        away = set(db.scalars(select(m.RosterAbsence.person_id).where(
            m.RosterAbsence.person_id.in_(list(members)), m.RosterAbsence.start < finish,
            m.RosterAbsence.finish > start)))
        def item(label):
            return counts.setdefault(label.strip().casefold(),dict(label=label, needed=0, assigned=0,
                confirmed=0,names=[],source="roster"))
        totals = {}
        for duty in rows:
            if duty.purpose == 'lineup':
                seats = records.read(db,duty.id,'published')['seats']
                for seat in seats:
                    entry = item(seat["position"])
                    key = entry["label"]
                    totals[key] = totals.get(key,0)+1
                    if entry["source"] in ("default","roster"):
                        entry["needed"] = max(entry["needed"],totals[key])
                if duty.group_id in teams:
                    group = db.get(Group,duty.group_id)
                    key = next((k for k in ("worship team","team",ministry["name"].casefold()+" team") if k in counts),None)
                    if key:
                        entry = counts[key]
                        entry["assigned"] += 1
                        entry["names"].append(group.name)
                        needs_cover = any(s['person_id'] in away for s in seats)
                        if needs_cover:
                            entry["needs_cover"] = True
                        entry["confirmed"] += int(not needs_cover and all(s['person_id'] in members and s['assignment'] and
                            personal_response(db.get(DutyAssignment,s['assignment'])) == "accepted" for s in seats))
                continue
            entry = item(duty.label)
            if duty.person_id:
                if duty.person_id not in members or personal_response(duty) in ("declined","withdrawn"):
                    continue
                entry["names"].append(members[duty.person_id])
                if duty.person_id in away:
                    entry["needs_cover"] = True
                elif personal_response(duty) == "accepted":
                    entry["confirmed"] += 1
            elif duty.group_id in teams:
                entry["names"].append(db.get(Group,duty.group_id).name)
                confirmed, needs_cover = replies.group_status(db, duty, away)
                entry["confirmed"] += int(confirmed)
                if needs_cover:
                    entry["needs_cover"] = True
            else:
                continue
            entry["assigned"] += 1
        if counts:
            result.append({**ministry, "editable":require_roster(db,actor,mid)[1], "duties":list(counts.values())})
    return result


@router.get("/{department_id}/lineups/{series_id}/{day}/conflicts")
def lineup_conflicts(department_id: int, series_id: int, day: date, actor=Depends(get_current_user),
                     service: EventService = Depends(EventService)):
    department, _ = require_roster(service.dao.db, actor, department_id, write=True)
    event = _handle(service.get_occurrence, series_id, day)
    if not relevant(service, department, event):
        raise HTTPException(404, "Event not available")
    return lineups.conflicts(service, event, department_id)


class AbsenceInput(BaseModel):
    start: datetime
    finish: datetime


@router.post("/mine/availability/add")
def add_absence(payload: AbsenceInput, actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    from src.app.rosters.models import RosterAbsence
    if not actor.person_id or payload.start.tzinfo or payload.finish.tzinfo or payload.start >= payload.finish:
        raise HTTPException(422, "Choose a valid local time range")
    db = service.dao.db
    row = RosterAbsence(person_id=actor.person_id, **payload.model_dump())
    db.add(row)
    db.flush()
    conflicts = []
    duties = db.scalars(select(DutyAssignment).join(m.DutyReply).where(
        m.DutyReply.person_id == actor.person_id, DutyAssignment.state == "published",
        or_(m.DutyReply.response.is_(None), m.DutyReply.response != "declined")))
    for duty in duties:
        context = replies.current(service, duty.id, actor.person_id)
        if context and lineups.absent_people(db, duty, [actor.person_id], [row]):
            leading.notify(db, duty, kind="roster_away")
            conflicts.append(dict(id=duty.id, label=duty.label, date=context[2]["date"]))
    db.commit()
    return dict(id=row.id, start=row.start, finish=row.finish, conflicts=conflicts)


@router.delete("/mine/availability/{absence_id}")
def remove_absence(absence_id: int, actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    from src.app.rosters.models import RosterAbsence
    db = service.dao.db
    row = db.get(RosterAbsence, absence_id)
    if not row or row.person_id != actor.person_id:
        raise HTTPException(404, "Unavailable period not found")
    db.delete(row)
    db.commit()
    return dict(removed=True)


class DatedChange(lineups.Change):
    series: int
    day: date


@router.post("/{department_id}/lineups/batch")
def batch_lineups(department_id: int, changes: list[DatedChange], actor=Depends(get_current_user),
                  service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    if not 1 <= len(changes) <= 100 or len({(c.series,c.day,c.slot) for c in changes}) != len(changes):
        raise HTTPException(422, "Choose up to 100 distinct line-ups")
    results = []
    for c in changes:
        try:
            results.append(save_change(service, department, c.series, c.day, c, commit=False))
        except HTTPException as exc:
            db.rollback()
            raise HTTPException(exc.status_code, f"{c.day} · {exc.detail} No changes saved.") from exc
    db.commit()
    return results


class Undo(BaseModel):
    revision: int
    action: Literal["discard", "remove"]


@router.post("/{department_id}/lineups/{parent_id}/undo")
def undo_lineup(department_id: int, parent_id: int, change: Undo, actor=Depends(get_current_user),
                service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    parent = db.scalar(select(DutyAssignment).filter_by(id=parent_id, department_id=department_id,
                                                        purpose="lineup").with_for_update())
    if not parent or parent.state == "cancelled" or parent.revision != change.revision:
        raise HTTPException(409, "The line-up changed. Reload this roster.")
    if change.action == 'discard' and not records.read(db,parent_id,'draft'):
        raise HTTPException(409, "There is no draft to discard")
    records.save(db,parent_id,'draft')
    if change.action == 'discard' and parent.state == "published":
        parent.revision += 1
        records.log(db,parent,'Discarded draft')
        db.commit()
        return lineups.describe(db,parent)
    ids = select(m.LineupSeat.assignment).filter_by(parent=parent_id,phase='published')
    for row in db.scalars(select(DutyAssignment).where(DutyAssignment.id.in_(ids)).with_for_update()):
        lineups.retire(db,row)
    lineups.retire(db,parent)
    db.commit()
    return None


@router.get("/{department_id}/history")
def roster_history(department_id: int, before: int | None = None, actor=Depends(get_current_user),
                   service: EventService = Depends(EventService)):
    db = service.dao.db
    require_roster(db, actor, department_id, write=True)
    query = select(m.RosterHistory).filter_by(ministry_id=department_id)
    if before:
        query = query.where(m.RosterHistory.id < before)
    rows = list(db.scalars(query.order_by(m.RosterHistory.id.desc()).limit(50)))
    from src.app.users.models.database.models import User
    actors = dict(db.execute(select(User.id, User.person_id).where(User.id.in_({r.actor_id for r in rows}))).all())
    names = {p.id:display(p) for p in db.scalars(select(Person).where(
        Person.id.in_({r.person_id for r in rows} | set(actors.values()))))}
    return [dict(id=r.id, date=r.day, action=r.action, label=r.label, person=names.get(r.person_id),
                 actor=names.get(actors.get(r.actor_id)), created=r.created) for r in rows]


class Override(BaseModel):
    scope: Literal["date", "series"]
    duty: str = Field(min_length=1,max_length=120,pattern=r"\S")
    count: int | None = Field(ge=0,le=100)


@router.put("/{department_id}/events/{series_id}/{day}/staffing")
def override_staffing(department_id: int, series_id: int, day: date, change: Override,
                      actor=Depends(get_current_user), service: EventService = Depends(EventService)):
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    db.refresh(department, with_for_update=True)
    event = _handle(service.get_occurrence,series_id,day)
    if event.status == "cancelled" or not relevant(service,department,event):
        raise HTTPException(422,"Choose an active event for this ministry")
    target = dict(ministry_id=department_id, series=series_id, event_type=event.event_type.id,
                  day=day if change.scope=="date" else None)
    for row in db.scalars(select(m.Requirement).filter_by(**target)):
        if row.duty.strip().casefold() == change.duty.strip().casefold():
            db.delete(row)
    if change.count is not None:
        db.add(m.Requirement(**target,duty=change.duty.strip(),count=change.count))
    db.add(m.RosterHistory(ministry_id=department_id,series=series_id,day=target['day'],actor_id=actor.user_id,
                           action=f"Staffing · {change.scope} · {change.count if change.count is not None else 'inherited'}",
                           label=change.duty))
    db.commit()
    return staffing(series_id,day,actor,service)


@router.post("/{department_id}/assignments/{slot_id}/remind/{person_id}")
def remind(department_id: int, slot_id: int, person_id: int, actor=Depends(get_current_user),
           service: EventService = Depends(EventService)):
    """Queue a single outstanding invitation. Never reset a reply or contact the whole team."""
    from datetime import timedelta
    from src.app.notifications.models import Notice
    from src.app.users.models.database.models import User

    db = service.dao.db
    require_roster(db, actor, department_id, write=True)
    slot = db.scalar(select(DutyAssignment).filter_by(
        id=slot_id, department_id=department_id, state="published").with_for_update())
    if not slot or not replies.current(service, slot_id, person_id, lock=True):
        raise HTTPException(409, "This assignment is no longer available. Refresh the roster.")
    lineups.check_absence(db, slot, [person_id])
    reply = db.scalar(select(m.DutyReply).filter_by(assignment_id=slot_id, person_id=person_id)
                      .with_for_update().execution_options(populate_existing=True))
    if reply and (reply.response or reply.delivery == "pending"):
        raise HTTPException(409, "Already answered or queued. Refresh the roster.")
    stamp = replies.now()
    if db.scalar(select(m.RosterHistory.id).filter_by(duty_id=slot_id, person_id=person_id,
                  action="Reminder queued").where(m.RosterHistory.created >= stamp - timedelta(minutes=15))):
        raise HTTPException(409, "A reminder was just queued. Please wait 15 minutes.")
    if not reply:
        reply = m.DutyReply(assignment_id=slot_id, person_id=person_id)
        db.add(reply)
    reply.delivery = "pending"
    reply.attempts = 0
    reply.next_attempt = stamp
    reply.token_hash = reply.destination_hash = None
    for uid in db.scalars(select(User.id).filter_by(person_id=person_id, enabled=True)):
        notice = db.scalar(select(Notice).filter_by(user_id=uid, target_type="roster_duty", target_id=slot_id))
        if notice:
            notice.created_at, notice.read_at = stamp, None
        else:
            db.add(Notice(user_id=uid, section="ministries", kind="roster_assigned",
                          target_type="roster_duty", target_id=slot_id))
    records.log(db, slot, "Reminder queued", person_id)
    db.commit()
    return {"queued": True}


@router.post("/{department_id}/lineups/review")
def review_lineups(department_id: int, ids: list[int], actor=Depends(get_current_user),
                   service: EventService = Depends(EventService)):
    """Check selected draft dates without publishing. Publication rechecks under the ministry lock."""
    db = service.dao.db
    department, _ = require_roster(db, actor, department_id, write=True)
    if not 1 <= len(ids) <= 100 or len(set(ids)) != len(ids):
        raise HTTPException(422, "Choose up to 100 distinct line-ups")
    query = select(DutyAssignment).filter_by(department_id=department_id, purpose="lineup").where(
        DutyAssignment.state != "cancelled", DutyAssignment.id.in_(ids))
    results = []
    by_date = {}
    for row in db.scalars(query):
        if not records.read(db, row.id, "draft"):
            raise HTTPException(409, "A draft changed. Refresh the roster.")
        key = (row.service_series_id, row.service_original_date)
        if key not in by_date:
            event = _handle(service.get_occurrence, *key)
            if event.status == "cancelled" or not relevant(service, department, event):
                raise HTTPException(409, "An event changed. Refresh the roster.")
            by_date[key] = lineups.conflicts(service, event, department_id)
        results.append(dict(id=row.id, **by_date[key]))
    if len(results) != len(ids):
        raise HTTPException(409, "A draft changed. Refresh the roster.")
    return results
