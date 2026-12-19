from datetime import date, time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import or_, select, tuple_

from src.app.access.ministry import roster_ids
from src.app.access.service import is_superadmin, scopes_for
from src.app.departments.ministry_types import CORPORATE_READING
from src.app.departments.models.database.models import Department, DepartmentPerson
from src.app.events.models.events import PlanView
from src.app.events.permissions import plan_capabilities, require_plan
from src.app.events.routers.event import _handle
from src.app.events.services.eventService import EventService
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment
from src.app.rosters import leading, replies
from src.app.departments.ministry_types import SERVICE_LEADING
from src.app.rosters.service import ministry_groups, personal_response
from src.app.sermons.service import lock_occurrence
from src.app.users.routers.login import get_current_user

router = APIRouter(prefix="/ministry-rosters", tags=["Ministry rosters"])


def _global(db, actor, permission):
    return "global" in scopes_for(db, actor.person_id, permission, user_id=actor.user_id)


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
    return select(Person).where(Person.archived_at.is_(None), or_(
        Person.id.in_(select(DepartmentPerson.person_id).where(DepartmentPerson.department_id == department_id)),
        Person.id.in_(select(GroupMembership.person_id).where(
            GroupMembership.status == "active", GroupMembership.group_id.in_(ministry_groups(department_id)),
        )),
    )).order_by(Person.first_name, Person.last_name, Person.id)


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


def view(db, row, *, editor=False, hide_reply=False):
    answer = "withdrawn" if row.purpose and row.response == "withdrawn" else personal_response(row)
    if hide_reply:
        answer = None
    assignee = db.get(Person if row.person_id else Group, row.person_id or row.group_id)
    return {**{key: getattr(row, key) for key in DutyInput.model_fields}, "id": row.id,
            "department_id": row.department_id, "state": row.state, "revision": row.revision,
            "reply_hidden": hide_reply, "response": answer, "response_source": "assignee" if answer else None,
            "team_replies": replies.team_replies(db, row) if editor and row.group_id and row.state == "published" else [],
            "assignee_name": display(assignee) if row.person_id else assignee.name}


def valid_choice(service, department, payload):
    db = service.dao.db
    if department.ministry_key == SERVICE_LEADING:
        leading.check(db, department, payload)
    if payload.plan_item_kind == "reading" and department.ministry_key != CORPORATE_READING:
        raise HTTPException(422, "Only the Corporate Bible Reading ministry can link reader assignments to a plan")
    if payload.person_id and not db.scalar(ministry_people(department.id).where(Person.id == payload.person_id)):
        raise HTTPException(422, "Choose an active member of this ministry")
    if payload.group_id and not db.scalar(ministry_groups(department.id).where(Group.id == payload.group_id)):
        raise HTTPException(422, "Choose an active team in this ministry")
    if payload.service_series_id:
        service_view = _handle(service.get_occurrence, payload.service_series_id, payload.service_original_date)
        if service_view.status == "cancelled" or not service_view.event_type.has_order_of_service:
            raise HTTPException(422, "Choose an active service")


def lock_slot(db, department_id, slot_id, revision):
    row = db.scalar(select(DutyAssignment).where(
        DutyAssignment.department_id == department_id, DutyAssignment.id == slot_id,
    ).with_for_update())
    if row is None:
        raise HTTPException(404, "Assignment not found")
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
    services = _handle(service.list_occurrences, start, end, order_of_service_only=True)
    keys = {(row.series_id, row.original_date) for row in services}
    # Include moved services by their stable original dates; filter by the current calendar window.
    service_filter = tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(sorted(keys))
    slots = db.scalars(select(DutyAssignment).where(
        DutyAssignment.department_id == department_id,
        or_(DutyAssignment.duty_date.between(start, end), service_filter),
    ).order_by(DutyAssignment.id))
    return {
        "ministry_name": department.name, "ministry_type": department.ministry_key, "can_edit": editor,
        "services": [{"series_id": row.series_id, "original_date": row.original_date,
                      "date": row.date, "time": row.start_time, "title": row.title, "status": row.status}
                     for row in services],
        "people": [{"id": member.id, "name": display(member)} for member in db.scalars(
            ministry_people(department_id).where(Person.id.in_(leading.member_ids(department_id)))
            if department.ministry_key == SERVICE_LEADING else ministry_people(department_id))] if editor else [],
        "teams": [] if department.ministry_key == SERVICE_LEADING else [{"id": team.id, "name": team.name} for team in db.scalars(
            select(Group).where(Group.id.in_(ministry_groups(department_id))).order_by(Group.name))] if editor else [],
        "slots": [view(db, row, editor=editor, hide_reply=not editor and row.person_id != actor.person_id) for row in slots if editor or row.state == "published"],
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
    if not allowed and not scopes_for(db, actor.person_id, "services.view", user_id=actor.user_id):
        raise HTTPException(403, "Calendar access required")
    query = select(DutyAssignment, Department.name).join(Department).where(
        DutyAssignment.state == "published", DutyAssignment.duty_date.between(start, end), Department.active.is_(True),
        Department.roster_enabled.is_(True),
    ).order_by(DutyAssignment.duty_date, DutyAssignment.start_time, DutyAssignment.id)
    if not allowed:
        active_teams = select(GroupMembership.group_id).where(
            GroupMembership.person_id == actor.person_id, GroupMembership.status == "active",
        ) if actor.person_id else select(GroupMembership.group_id).where(False)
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
    group_ids = set(db.scalars(ministry_groups(department.id)))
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
            raise HTTPException(422, "Choose active teams in this ministry. Nothing was saved.")
        if assignment.service_series_id:
            if reading:
                if not assignment.person_id:
                    raise HTTPException(422, "Choose an individual for Corporate Bible Reading.")
                data["plan_item_kind"] = "reading"
                data["label"] = "Corporate Scripture reading"
            scheduled = _handle(service.get_occurrence, assignment.service_series_id, assignment.service_original_date)
            if scheduled.status == "cancelled" or not scheduled.event_type.has_order_of_service:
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
