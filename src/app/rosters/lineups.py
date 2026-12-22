"""Per-event team selection. Only individual seats generate invitations."""
import json

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.app.departments.organisation import group_members, member_ids
from src.app.people.models.database.models import Person
from src.app.rosters import replies, records, models as m
from src.app.rosters.models import DutyAssignment, RosterPreferences, TeamLineup
from src.app.rosters.service import ministry_groups, rosterable_groups, personal_response


class Seat(BaseModel):
    position: str = Field(min_length=1, max_length=64, pattern=r"\S")
    person_id: int | None = None


class Template(BaseModel):
    team: int
    seats: list[Seat] = Field(min_length=1, max_length=60)


class Capability(BaseModel):
    name: str
    people: list[int]


class Requirement(BaseModel):
    event_type: int
    duty: str = Field(min_length=1, max_length=120, pattern=r"\S")
    count: int = Field(ge=1, le=100)


class Settings(BaseModel):
    requirements: list[Requirement] = Field(default_factory=list, max_length=100)
    revision: int = 0
    templates: list[Template] = Field(default_factory=list, max_length=100)
    positions: list[Capability] = Field(default_factory=list)

    @property
    def capabilities(self):
        return {p.name: p.people for p in self.positions}
    duties: list[str] = Field(default_factory=list, max_length=60)


class Change(Template):
    slot: int = Field(default=1, ge=1, le=20)
    revision: int
    publish: bool = False
    acknowledged: list[int] = Field(default_factory=list)
    responses: dict[int, str | None] = Field(default_factory=dict)


def settings(db, mid):
    row = db.get(RosterPreferences, mid)
    if not row:
        return Settings()
    from src.app.events.ministry_links import ministry_type_ids
    linked = ministry_type_ids(db, mid)
    def rows(model, order):
        return db.scalars(select(model).where(model.ministry_id == mid).order_by(*order))
    people = set(db.scalars(member_ids(mid)))
    positions = {r.name: [] for r in rows(m.Position, [m.Position.ordering])}
    for c in rows(m.Capability, [m.Capability.person_id]):
        if c.person_id in people:
            positions[c.position].append(c.person_id)
    teams = set(db.scalars(ministry_groups(mid)))
    defaults = {}
    for r in rows(m.DefaultSeat, [m.DefaultSeat.team, m.DefaultSeat.ordinal]):
        if r.team in teams:
            defaults.setdefault(r.team, []).append(Seat(position=r.position, person_id=r.person_id))
    for team, seats in defaults.items():
        eligible = set(db.scalars(group_members(team)))
        for seat in seats:
            if seat.person_id not in eligible or seat.person_id not in positions[seat.position]:
                seat.person_id = None
    return Settings(revision=row.revision, duties=json.loads(row.settings),
                    positions=[Capability(name=k, people=v) for k,v in positions.items()],
                    templates=[Template(team=t, seats=v) for t,v in defaults.items()],
                    requirements=[Requirement(event_type=r.event_type, duty=r.duty, count=r.count)
                                  for r in rows(m.Requirement, [m.Requirement.id])
                                  if r.series is None and r.event_type in linked])


def check(db, mid, template, config, usual=False):
    groups = ministry_groups(mid) if usual else rosterable_groups(mid)
    if template.team not in db.scalars(groups):
        raise HTTPException(422, "Choose a team enabled for rostering in this ministry")
    members = set(db.scalars(group_members(template.team) if usual else member_ids(mid)))
    seen = set()
    for seat in template.seats:
        pid = seat.person_id
        if seat.position not in config.capabilities:
            raise HTTPException(422, "Set up this position first")
        if pid is None:
            continue
        if pid not in members or pid not in config.capabilities[seat.position]:
            raise HTTPException(422, f"Choose an eligible member for {seat.position}")
        if (pid, seat.position) in seen:
            raise HTTPException(422, "A member cannot fill the same position twice")
        if not usual and template.publish and any(member == pid for member, _ in seen) and pid not in template.acknowledged:
            raise HTTPException(422, "Review people serving in multiple positions")
        seen.add((pid, seat.position))


def configure(db, mid, config):
    if settings(db, mid).revision != config.revision:
        raise HTTPException(409, "Settings changed. Reload before saving.")
    from src.app.events.ministry_links import ministry_type_ids
    linked = ministry_type_ids(db, mid)
    keys = {(r.event_type, r.duty.strip().casefold()) for r in config.requirements}
    if len(keys) != len(config.requirements) or any(k[0] not in linked for k in keys):
        raise HTTPException(422, "Choose unique duties for linked event types")
    if len(config.capabilities) != len(config.positions):
        raise HTTPException(422, "Use distinct position names")
    members = set(db.scalars(member_ids(mid)))
    if any(not name.strip() or len(name) > 64 or set(ids) - members for name, ids in config.capabilities.items()):
        raise HTTPException(422, "Check position names and membership")
    if any(not name.strip() or len(name) > 120 for name in config.duties):
        raise HTTPException(422, "Check duty names")
    for template in config.templates:
        check(db, mid, template, config, usual=True)
    config.revision += 1
    records.write_settings(db, mid, config)
    db.commit()
    return config


def slot_number(db, parent):
    return db.scalar(select(m.LineupSeat.slot).filter_by(parent=parent.id))


def serving_team(db, duty):
    return db.scalar(select(m.LineupSeat.team).filter_by(assignment=duty.id))


def describe(db, parent, eligible=None, away=None):
    draft = records.read(db, parent.id, "draft")
    published = records.read(db, parent.id, "published")
    data = draft or published
    if eligible is None:
        eligible = set(db.scalars(member_ids(parent.department_id)))
    live = []
    for seat in published['seats'] if published else []:
        if seat['assignment']:
            row = db.get(DutyAssignment, seat['assignment'])
            live.append(dict(seat, delivery=replies.delivery_status(row, row.person_id),
                             unavailable=row.person_id in (away or ()), response=personal_response(row) if seat['person_id'] in eligible else "withdrawn"))
    for seat in data['seats']:
        if seat['person_id'] not in eligible or (seat.get("assignment") and
                db.get(DutyAssignment, seat["assignment"]).response == "withdrawn"):
            seat['person_id'] = None
    return dict(data, id=parent.id, revision=parent.revision, draft=bool(draft), live=live,
                live_team=parent.group_id, series=parent.service_series_id, day=parent.service_original_date)


def apply(db, mid, series, day, change, *, commit=True):
    config = settings(db, mid)
    check(db, mid, change, config)
    base = dict(department_id=mid, service_series_id=series, service_original_date=day)
    rows = list(db.scalars(select(DutyAssignment).filter_by(**base).where(
        DutyAssignment.state != "cancelled").order_by(DutyAssignment.id).with_for_update()))
    parents = [r for r in rows if r.purpose == "lineup"]
    parent = next((r for r in parents if slot_number(db, r) == change.slot), None)
    others = [r.id for r in parents if r != parent]
    if others and db.scalar(select(m.LineupSeat.parent).where(
            m.LineupSeat.parent.in_(others), m.LineupSeat.team == change.team)):
        raise HTTPException(409, "This team already has a line-up for this event")
    if (parent.revision if parent else 0) != change.revision:
        raise HTTPException(409, "Someone changed this line-up. Refresh to review it.")
    if not parent:
        if any(r.group_id and r.purpose != "lineup" for r in rows):
            raise HTTPException(409, "A team assignment already exists for this date")
        parent = DutyAssignment(**base, group_id=change.team, purpose="lineup", label="Team", revision=0)
        db.add(parent)
        db.flush()
        db.add(TeamLineup(assignment_id=parent.id))
        db.flush()
    parent.revision += 1
    data = Template(team=change.team, seats=change.seats).model_dump()
    data['slot'] = change.slot
    if change.publish:
        previous = (records.read(db, parent.id, 'published') or {}).get('seats', [])
        own = {s.get('assignment') for s in previous}
        current = {r.id: r for r in rows if r.id in own and r.purpose == "position"}
        if any(r.purpose == 'position' and r.id not in own and personal_response(r) != 'declined'
               and r.person_id in {s.person_id for s in change.seats} for r in rows):
            raise HTTPException(409, "Someone is already serving with another team for this event")
        eligible = set(db.scalars(member_ids(mid)))
        if {key: personal_response(r) if r.person_id in eligible else "withdrawn" for key, r in current.items()} != change.responses:
            raise HTTPException(409, "Replies changed. Review the latest responses.")
        retained = set()
        for seat in data['seats']:
            if not seat['person_id']:
                continue
            match = next((s for s in previous if parent.group_id == change.team and
                          s.get('assignment') in current and current[s['assignment']].response != 'withdrawn' and
                          s['person_id'] == seat['person_id'] and s['position'] == seat['position']), None)
            if match:
                seat['assignment'] = match['assignment']
                retained.add(match['assignment'])
                continue
            duty = DutyAssignment(**base, person_id=seat['person_id'], label=seat['position'], purpose='position')
            db.add(duty)
            db.flush()
            replies.publish_duty(db, duty)
            seat['assignment'] = duty.id
        for key, row in current.items():
            if key not in retained:
                retire(db, row)
        parent.state = 'published'
        parent.group_id = change.team
        records.save(db, parent.id, 'published', data)
        records.save(db, parent.id, 'draft')
        records.log(db, parent, 'Published line-up')
    else:
        if parent.state == 'draft':
            parent.group_id = change.team
        records.save(db, parent.id, 'draft', data)
        records.log(db, parent, 'Saved draft')
    if commit:
        db.commit()
    else:
        db.flush()
    return describe(db, parent)


def interval(event):
    from datetime import datetime, time, timedelta
    start = datetime.combine(event.date, event.start_time or time.min)
    finish = datetime.combine(event.date, event.end_time or time.max)
    if finish <= start:
        finish += timedelta(days=1)
    return start, finish


def conflicts(service, event, mid):
    """Only return person IDs. Never disclose the other ministry or event."""
    from datetime import datetime, timedelta, time
    from sqlalchemy import and_, or_, tuple_
    from src.app.rosters.models import RosterAbsence
    db = service.dao.db
    start, finish = interval(event)
    members = member_ids(mid)
    absent = set(db.scalars(select(RosterAbsence.person_id).where(
        RosterAbsence.person_id.in_(members), RosterAbsence.start < finish, RosterAbsence.finish > start)))
    first = start.date() - timedelta(days=1)
    events = {(e.series_id, e.original_date): e for e in service.list_occurrences(
        first, finish.date(), include_cancelled=False)}
    rows = db.scalars(select(DutyAssignment).where(
        DutyAssignment.state != 'cancelled',
        or_(DutyAssignment.person_id.in_(members),
            and_(DutyAssignment.group_id.is_not(None), DutyAssignment.purpose.is_(None))),
        or_(DutyAssignment.duty_date.between(first, finish.date()),
            tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(list(events)))))
    busy = set()
    drafts = db.execute(select(m.LineupSeat.person_id, DutyAssignment).join(
        DutyAssignment, DutyAssignment.id == m.LineupSeat.parent).where(
        m.LineupSeat.phase == 'draft', m.LineupSeat.person_id.in_(members),
        DutyAssignment.state != 'cancelled',
        tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(list(events))))
    for pid, parent in drafts:
        key = (parent.service_series_id, parent.service_original_date)
        if key == (event.series_id, event.original_date) and parent.department_id == mid:
            continue
        left, right = interval(events[key])
        if left < finish and start < right:
            busy.add(pid)
    for row in rows:
        key = (row.service_series_id, row.service_original_date)
        if (key == (event.series_id, event.original_date) and row.department_id == mid
                and row.purpose == 'position') or personal_response(row) in ('declined', 'withdrawn'):
            continue
        if row.duty_date:
            left = datetime.combine(row.duty_date, row.start_time or time.min)
            right = datetime.combine(row.duty_date, time.max)
        else:
            left, right = interval(events[key])
        if left < finish and start < right:
            if row.person_id:
                busy.add(row.person_id)
            else:
                invited = replies.assignees(row).with_only_columns(Person.id)
                busy.update(pid for pid in db.scalars(invited.where(Person.id.in_(members)))
                            if personal_response(row, pid) not in ("declined", "withdrawn"))
    return dict(absent=sorted(absent), busy=sorted(busy))


def retire(db, row):
    if row.purpose == 'position' and personal_response(row) not in ('declined', 'withdrawn'):
        from src.app.notifications.models import Notice
        from src.app.users.models.database.models import User
        for uid in db.scalars(select(User.id).where(User.person_id == row.person_id, User.enabled.is_(True))):
            db.add(Notice(user_id=uid, section='ministries', kind='roster_released',
                          target_type='roster_release', target_id=row.id))
    records.log(db, row, 'Released')
    row.state = 'cancelled'
    row.revision += 1
    for reply in row.replies:
        reply.token_hash = None
        reply.delivery = 'obsolete'


def withdraw_departures(db):
    """Persist withdrawals so rejoining a ministry never revives an old invitation."""
    from sqlalchemy import and_, func, or_
    from src.app.events.models.database.models import EventOccurrence as Occurrence
    today = replies.local_now().date()
    duty = DutyAssignment
    query = select(duty).outerjoin(Occurrence, and_(
        Occurrence.series_id == duty.service_series_id, Occurrence.original_date == duty.service_original_date
    )).where(duty.state == "published", or_(duty.purpose == "position",
             and_(duty.group_id.is_not(None), duty.purpose.is_(None))),
             func.coalesce(Occurrence.moved_to_date, duty.service_original_date, duty.duty_date) >= today
             ).order_by(duty.id).with_for_update(of=duty)
    ministries, groups = {}, {}
    for row in db.scalars(query):
        if row.person_id:
            if row.department_id not in ministries:
                ministries[row.department_id] = set(db.scalars(member_ids(row.department_id)))
            if row.person_id in ministries[row.department_id] or row.response == "withdrawn":
                continue
            records.log(db, row, "Left ministry · " + (personal_response(row) or "pending"))
            row.response = "withdrawn"
            row.revision += 1
            for r in row.replies:
                r.token_hash = r.destination_hash = None
                r.delivery = "obsolete"
        else:
            key = (row.department_id, row.group_id)
            if key not in groups:
                groups[key] = set(db.scalars(replies.assignees(row).with_only_columns(Person.id)))
            for r in list(row.replies):
                if r.person_id not in groups[key]:
                    records.log(db, row, "Left team · " + (r.response or "pending"), r.person_id)
                    row.replies.remove(r)


def pause(db, row):
    """Keep a reviewable proposal while closing all live invitations."""
    if row.purpose in ("position", "service_leader"):
        retire(db, row)
        return
    if row.purpose == "lineup":
        if not records.read(db, row.id, "draft"):
            proposal = records.read(db, row.id, "published")
            for seat in proposal["seats"]:
                seat.pop("assignment", None)
            records.save(db, row.id, "draft", proposal)
        records.save(db, row.id, "published")
    for r in row.replies:
        records.log(db, row, "Event removed · " + (r.response or "pending"), r.person_id)
    replies.clear_invitations(db, row)
    row.revision += 1
    row.state = "draft"
    records.log(db, row, "Event removed · review required")


def schedule_changed(db, occurrence, *, cancelled):
    if not cancelled:
        return
    rows = db.scalars(select(DutyAssignment).filter_by(
        service_series_id=occurrence.series_id, service_original_date=occurrence.original_date,
        state="published").order_by(DutyAssignment.id).with_for_update()).all()
    for row in rows:
        if row.purpose != "service_leader":
            pause(db, row)


def absent_people(db, duty, people, periods=None, event=None):
    from datetime import datetime, time
    if periods is None:
        periods = list(db.scalars(select(m.RosterAbsence).where(m.RosterAbsence.person_id.in_(people)))) if people else []
    if not periods:
        return set()
    if duty.duty_date:
        start = datetime.combine(duty.duty_date, duty.start_time or time.min)
        finish = datetime.combine(duty.duty_date, time.max)
    else:
        from src.app.events.daos.eventDAO import EventDAO
        from src.app.events.services.eventService import EventService
        start, finish = interval(event or EventService(EventDAO(db)).get_occurrence(
            duty.service_series_id, duty.service_original_date))
    return {r.person_id for r in periods if r.person_id in people and r.start < finish and r.finish > start}


def check_absence(db, duty, people):
    if absent_people(db, duty, people):
        raise HTTPException(409, f"Someone is unavailable for {duty.label}. Review this assignment.")


def snapshot(service, series, since=None, *, only=False):
    rows = service.dao.db.scalars(select(DutyAssignment).filter_by(
        service_series_id=series.id, state="published").where(
        (DutyAssignment.service_original_date == since if only else DutyAssignment.service_original_date >= (since or series.start_date))))
    cache = {}
    return {r.id: effective(service, r, cache) for r in rows}


def effective(service, row, cache):
    key = (row.service_series_id, row.service_original_date)
    if key in cache:
        return cache[key]
    from src.app.events.services.eventService import NoOccurrenceException
    try:
        e = service.get_occurrence(row.service_series_id, row.service_original_date)
        cache[key] = (e.date, e.start_time)
    except NoOccurrenceException:
        cache[key] = None
    return cache[key]


def refresh_times(service, previous):
    if not previous:
        return
    db = service.dao.db
    rows = db.scalars(select(DutyAssignment).where(DutyAssignment.id.in_(previous),
                      DutyAssignment.state == "published").order_by(DutyAssignment.id)
                      .with_for_update().execution_options(populate_existing=True))
    cache = {}
    for r in rows:
        current = effective(service, r, cache)
        if previous[r.id] == current:
            continue
        if current is None:
            pause(db, r)
        else:
            r.revision += 1
            if r.purpose == 'lineup':
                continue
            # Preserve declines. Pending links already validate the displayed time on confirmation.
            for reply in r.replies:
                if reply.response in ('accepted','tentative'):
                    records.log(db,r,'Rescheduled · previous reply ' + reply.response,reply.person_id)
                    reply.response = reply.responded_at = reply.token_hash = None
                    reply.delivery = 'pending'
                    reply.attempts = 0
                    reply.next_attempt = replies.now()
                    from src.app.notifications.models import Notice
                    from src.app.users.models.database.models import User
                    for uid in db.scalars(select(User.id).where(User.person_id==reply.person_id,User.enabled.is_(True))):
                        if not db.scalar(select(Notice.id).filter_by(user_id=uid,target_id=r.id,target_type="roster_duty",read_at=None)):
                            db.add(Notice(user_id=uid, section="ministries", kind="roster_assigned",target_type="roster_duty",target_id=r.id))
