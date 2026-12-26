"""Private attendance registers. A saved occurrence owns its frozen roster and revisions."""
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func

from src.app.events.models.database.models import (
    AttendanceChange, AttendanceVisitor, EventOccurrence, EventSeries,
)
from src.app.events.permissions import forbid, has_global
from src.app.events.services.eventService import EventService, NoOccurrenceException
from src.app.groups.models.database.models import GroupMembership
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor, is_admin
from src.app.users.models.database.models import User

router = APIRouter(prefix="/attendance", tags=["Attendance"])
tz = ZoneInfo("Africa/Johannesburg")


class Extra(BaseModel):
    person_id: int | None = None
    visitor_id: int | None = None
    name: str = Field("", max_length=100)
    first: bool = False


class Register(BaseModel):
    marks: list[Literal[0, 1, 2, 3]]
    extra: list[Extra] = Field(default_factory=list, max_length=5000)
    anonymous: int = Field(0, ge=0, le=999999)
    first: int = Field(0, ge=0)
    room: int | None = Field(None, ge=0, le=999999)
    note: str = Field("", max_length=2000)


class Change(BaseModel):
    version: int
    action: Literal["enable", "save", "complete", "helpers", "discard"]
    payload: Register | None = Field(None, alias='register')
    original_ids: list[int] | None = None
    member_ids: list[int] = Field(default_factory=list)
    helpers: list[int] = Field(default_factory=list, max_length=50)
    reason: str = Field("", max_length=300)
    confirm_zero: bool = False


def check(ok, message):
    if not ok:
        raise HTTPException(422, message)


def display(p):
    return " ".join(filter(None, [p.first_name, p.last_name])) or f"Person {p.id}"


def leaders(db, actor):
    if not actor.person_id:
        return set()
    from src.app.departments.organisation import main_leaders
    return set(db.scalars(main_leaders().with_only_columns(GroupMembership.group_id)
                          .where(GroupMembership.person_id == actor.person_id)))


def access(actor, admin, groups, series, row):
    gid = row.attendance_group if row and row.attendance_version else series.group_id
    manage = admin or gid in groups or (not gid and series.created_by_user_id == actor.id)
    return manage, manage or bool(row and actor.id in (row.attendance_helpers or [])), gid


def started(view):
    now = datetime.now(tz)
    return view.date < now.date() or (view.date == now.date() and (
        not view.start_time or view.start_time <= now.time()))


def roster(db, gid, day):
    if not gid:
        return []
    from src.app.departments.organisation import automatic_sources
    from src.app.groups.models.database.models import Group
    sources = automatic_sources().subquery()
    combined = db.get(Group, gid)
    automatic = combined and combined.automatic
    ids = select(sources.c.source_id).where(sources.c.group_id == gid) if automatic else [gid]
    result = {}
    for p, membership in db.execute(select(Person, GroupMembership)
            .join(GroupMembership, Person.id == GroupMembership.person_id)
            .where(GroupMembership.group_id.in_(ids))
            .order_by(Person.first_name, Person.last_name, Person.id)):
        joined = membership.current_period_start or membership.date_joined
        active = (not joined or joined <= day) and (
            membership.date_left > day if membership.date_left else membership.status == "active")
        if active or any((not h["start"] or h["start"] <= day.isoformat()) and
                         day.isoformat() < h["end"] for h in membership.previous_periods or []):
            if not automatic or not p.archived_at:
                result[p.id] = {"id": p.id, "name": display(p)}
    return list(result.values())


def can_record(db, actor):
    if is_admin(actor) or leaders(db, actor):
        return True
    if db.scalar(select(EventSeries.id).where(EventSeries.created_by_user_id == actor.id,
                                              EventSeries.group_id.is_(None)).limit(1)):
        return True
    return any(actor.id in (ids or []) for ids in db.scalars(
        select(EventOccurrence.attendance_helpers).where(EventOccurrence.attendance_helpers.is_not(None))))


def describe(view, row, manage, gid):
    data = (row and row.attendance_data) or {}
    mode = (row and row.attendance_mode) or view.attendance_mode or "off"
    if mode != "off":
        mode = "group" if gid else "both" if mode == "group" else mode
    if not manage and data.get("published"):
        data = dict(data, draft=None)
    return dict(key=view.key, title=view.title, date=view.date, time=view.start_time,
                group_id=gid, group_name=data.get("group_name", view.group_name),
                mode=mode, manage=manage, version=(row and row.attendance_version) or 0,
                helpers=(row.attendance_helpers or []) if manage and row else [],
                **{k: data.get(k) for k in ("members", "draft", "published")})


@router.get("")
def meetings(end: date | None = None, service: EventService = Depends(EventService),
             actor=Depends(get_sermon_actor)):
    db = service.dao.db
    end = end or datetime.now(tz).date()
    views = service.list_occurrences(end-timedelta(days=89), end, include_cancelled=False)
    series = {s.id: s for s in db.scalars(select(EventSeries).where(
        EventSeries.id.in_({v.series_id for v in views})))}
    rows = {r.id: r for r in db.scalars(select(EventOccurrence).where(
        EventOccurrence.id.in_({v.id for v in views if v.id})))}
    if not actor.enabled:
        forbid()
    groups, admin = leaders(db, actor), is_admin(actor)
    result = []
    for v in reversed(views):
        row = rows.get(v.id)
        manage, allowed, gid = access(actor, admin, groups, series[v.series_id], row)
        if allowed and started(v):
            result.append(describe(v, row, manage, gid))
    return result


def resolve(service, actor, sid, day, lock=False):
    db = service.dao.db
    stmt = select(EventSeries).where(EventSeries.id == sid)
    series = db.scalar(stmt.with_for_update() if lock else stmt)
    if not series:
        forbid()
    row = service.dao.get_occurrence(sid, day)
    manage, allowed, gid = access(actor, is_admin(actor), leaders(db, actor), series, row)
    if not allowed or not getattr(actor, "enabled", True):
        forbid()
    try:
        v = service.get_occurrence(sid, day)
    except NoOccurrenceException:
        raise HTTPException(404, "Meeting unavailable")
    check(v.status != "cancelled" and started(v), "Meeting unavailable")
    return v, row, manage, gid, series


@router.get("/outstanding")
def outstanding(service: EventService = Depends(EventService), actor=Depends(get_sermon_actor),
                count_only: bool = False):
    rows = [m for m in meetings(None, service, actor)
            if m["mode"] != "off" and (not m["published"] or m["draft"])]
    if count_only:
        return {"count": len(rows)}
    return [{key: m[key] for key in ("key", "title", "date", "time", "group_id")} for m in rows]


@router.get("/{sid}/{day}")
def detail(sid: int, day: date, service: EventService = Depends(EventService),
           actor=Depends(get_sermon_actor)):
    db = service.dao.db
    v, row, manage, gid, _ = resolve(service, actor, sid, day)
    result = describe(v, row, manage, gid)
    if result["members"] is None:
        result["members"] = roster(db, gid, v.date)
    visitors = []
    if gid or row:
        scope = AttendanceVisitor.group_id == gid if gid and manage else AttendanceVisitor.origin == row.id
        visitors = [dict(id=x.id, name=x.name, person_id=x.person_id) for x in
                    db.scalars(select(AttendanceVisitor).where(scope).order_by(AttendanceVisitor.id.desc()))]
    result["helper_names"] = [dict(id=u.id, name=display(u)) for u in db.scalars(
        select(User).where(User.id.in_(result["helpers"])))] if result["helpers"] else []
    return dict(**result, visitors=visitors, convert=manage and has_global(db, actor, "people.create"))


@router.get("/{sid}/{day}/search")
def search(sid: int, day: date, q: str = Query(min_length=2, max_length=80),
           helpers: bool = False, service: EventService = Depends(EventService),
           actor=Depends(get_sermon_actor)):
    view, row, manage, gid, _ = resolve(service, actor, sid, day)
    if not helpers and describe(view, row, manage, gid)["mode"] in ("off", "room"):
        forbid()
    if helpers and not manage:
        forbid()
    check(len(q.strip()) >= 2, "Enter two letters")
    stmt = select(Person, User.id).outerjoin(User, (Person.id == User.person_id) & User.enabled)
    if helpers:
        stmt = stmt.where(User.id.is_not(None))
    stmt = stmt.where(Person.archived_at.is_(None), func.lower(
        func.coalesce(Person.first_name, "") + " " + func.coalesce(Person.last_name, "")
    ).contains(q.strip().lower(), autoescape=True)).order_by(Person.id).limit(12)
    return [dict(id=uid if helpers else p.id, name=display(p))
            for p, uid in service.dao.db.execute(stmt)]


def validate(reg, mode, members, completing, zero):
    check(len(reg.marks) == len(members), "Group list changed. Reload attendance.")
    check(reg.first <= reg.anonymous, "First visits exceed guests")
    check(mode != "room" or not reg.extra, "Headcount only")
    check(mode != "names" or not reg.anonymous, "Names required")
    if completing:
        check(0 not in reg.marks, "Mark all regulars")
        total = reg.marks.count(1) + len(reg.extra) + reg.anonymous
        if mode in ("room", "both"):
            check(reg.room is not None and reg.room >= total, "Check the room total")
            total = reg.room
        check(total or zero, "Confirm zero attendance")


def resolve_entries(db, row, reg, members):
    seen = {p["id"] for p in members}
    visitors = set()
    for a in reg.extra:
        if a.person_id is not None:
            p = db.get(Person, a.person_id)
            check(p and not p.archived_at and not a.visitor_id and not a.first, "Invalid person")
            a.name = display(p)
            pid = p.id
        else:
            if a.visitor_id:
                v = db.get(AttendanceVisitor, a.visitor_id)
                check(v and v.group_id == row.attendance_group and
                      (v.group_id or v.origin == row.id), "Visitor unavailable")
            else:
                check(a.name.strip(), "Visitor name required")
                v = AttendanceVisitor(name=a.name.strip(), group_id=row.attendance_group, origin=row.id)
                db.add(v)
                db.flush()
            check(v.id not in visitors, "Visitor already present")
            visitors.add(v.id)
            a.name, a.visitor_id, pid = v.name, v.id, v.person_id
        if pid:
            check(pid not in seen, "Already on this register")
            seen.add(pid)


@router.put("/{sid}/{day}")
def update(sid: int, day: date, change: Change, service: EventService = Depends(EventService),
           actor=Depends(get_sermon_actor)):
    db = service.dao.db
    v, row, manage, gid, series = resolve(service, actor, sid, day, True)
    row = row or service._materialise(series, day, commit=False)
    db.flush()
    if change.version != (row.attendance_version or 0):
        raise HTTPException(409, "Another recorder changed this meeting. Reload before continuing.")
    data = dict(row.attendance_data or {})
    if not manage and (change.action not in ("save", "complete") or data.get("published")):
        forbid()
    row.attendance_group = gid
    mode = describe(v, row, manage, gid)["mode"]
    if change.action == "enable":
        check(mode == "off", "Already enabled")
        mode = "group" if gid else "both"
    elif change.action == "helpers":
        ids = set(change.helpers)
        check(db.query(User).filter(User.enabled, User.id.in_(ids)).count() == len(ids), "Unknown helper")
        row.attendance_helpers = sorted(ids)
    elif change.action == "discard":
        check(data.get("published"), "No completed register")
        data.pop("draft", None)
    else:
        reg = change.payload
        check(mode != "off" and reg, "Enable attendance first")
        if "members" not in data:
            data.update(members=roster(db, gid, v.date), group_name=v.group_name)
        old_ids = [m["id"] for m in data["members"]]
        if change.original_ids is not None and old_ids == change.original_ids and old_ids != change.member_ids:
            if not manage or not gid or data.get("published"):
                forbid()
            check(len(set(change.member_ids)) == len(change.member_ids), "Repeated member")
            available = {m["id"]: m for m in data["members"]}
            for p in db.scalars(select(Person).where(Person.id.in_(set(change.member_ids) - set(old_ids)),
                                                    Person.archived_at.is_(None))):
                available[p.id] = {"id": p.id, "name": display(p)}
            check(set(change.member_ids) <= available.keys(), "Unavailable person")
            data["members"] = [available[i] for i in change.member_ids]
        if [m["id"] for m in data["members"]] != change.member_ids:
            raise HTTPException(409, "Group list changed. Reload before marking members.")
        completing = change.action == "complete"
        validate(reg, mode, data["members"], completing, change.confirm_zero)
        resolve_entries(db, row, reg, data["members"])
        if completing:
            check(not data.get("published") or change.reason.strip(), "Give a correction reason")
            data.pop("draft", None)
            data["published"] = reg.model_dump()
        else:
            data["draft"] = reg.model_dump()
    row.attendance_data = data
    row.attendance_mode = mode
    row.attendance_version = change.version + 1
    db.add(AttendanceChange(occurrence_id=row.id, actor_id=actor.id,
                            snapshot=dict(data=data, action=change.action, reason=change.reason,
                                          helpers=row.attendance_helpers)))
    from src.app.reporting.attendance import project
    project(db, row)
    db.commit()
    return detail(sid, day, service, actor)



class Link(BaseModel):
    name: str = Field(max_length=100)
    person_id: int | None = None


@router.post("/{sid}/{day}/visitors/{visitor_id}")
def convert(sid: int, day: date, visitor_id: int, link: Link,
            service: EventService = Depends(EventService), actor=Depends(get_sermon_actor)):
    db = service.dao.db
    _, row, manage, gid, _ = resolve(service, actor, sid, day, True)
    if not manage or not has_global(db, actor, "people.create") or not row:
        forbid()
    visitor = db.get(AttendanceVisitor, visitor_id, with_for_update=True)
    if not visitor or visitor.group_id != gid or (not gid and visitor.origin != row.id):
        forbid()
    if visitor.person_id:
        return {"id": visitor.person_id}
    if link.person_id:
        person = db.get(Person, link.person_id)
        check(person and not person.archived_at, "Invalid person")
        linked = set(db.scalars(select(AttendanceVisitor.id).where(AttendanceVisitor.person_id == person.id)))
        for meeting in db.scalars(select(EventOccurrence).where(EventOccurrence.attendance_group == gid)):
            data = meeting.attendance_data or {}
            for version in ("published", "draft"):
                entries = data.get(version, {}).get("extra", [])
                if any(e["visitor_id"] == visitor_id for e in entries):
                    check(not any(e["id"] == person.id for e in data["members"]) and
                          not any(e["person_id"] == person.id or e["visitor_id"] in linked for e in entries),
                          "Already on a shared register")
    else:
        first, _, last = link.name.strip().partition(" ")
        check(first, "Name required")
        existing = db.scalar(select(Person.id).where(
            func.lower(Person.first_name) == first.lower(),
            func.lower(func.coalesce(Person.last_name, "")) == last.lower(),
            Person.archived_at.is_(None)).limit(1))
        check(not existing, "A matching name already exists. Search and link the existing person.")
        person = Person(first_name=first, last_name=last, lifecycle_status="visitor")
        db.add(person)
        db.flush()
    visitor.person_id = person.id
    db.add(AttendanceChange(occurrence_id=row.id, actor_id=actor.id,
                            snapshot=dict(action="link", visitor=visitor_id, person=person.id)))
    db.commit()
    return {"id": visitor.person_id}
