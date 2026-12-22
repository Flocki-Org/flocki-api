"""Per-event team selection. Only individual seats generate invitations."""
import json

from fastapi import HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from src.app.departments.organisation import group_members, member_ids
from src.app.rosters import replies
from src.app.rosters.models import DutyAssignment, RosterPreferences, TeamLineup
from src.app.rosters.service import ministry_groups, personal_response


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
    return Settings.model_validate_json(row.settings) if row else Settings()


def check(db, mid, template, config, usual=False):
    if template.team not in db.scalars(ministry_groups(mid)):
        raise HTTPException(422, "Choose a team in this ministry")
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
    db.merge(RosterPreferences(ministry_id=mid, revision=config.revision, settings=config.model_dump_json()))
    db.commit()
    return config


def slot_number(db, parent):
    record = db.get(TeamLineup, parent.id)
    return json.loads(record.draft or record.published).get('slot', 1)


def serving_team(db, duty):
    rows = db.execute(select(DutyAssignment.group_id, TeamLineup.published).join(
        TeamLineup, TeamLineup.assignment_id == DutyAssignment.id).where(
        DutyAssignment.department_id == duty.department_id, DutyAssignment.purpose == "lineup",
        DutyAssignment.service_series_id == duty.service_series_id,
        DutyAssignment.service_original_date == duty.service_original_date, DutyAssignment.state == "published"))
    return next((gid for gid, data in rows if data and any(
        s.get('assignment') == duty.id for s in json.loads(data)['seats'])), None)


def describe(db, parent):
    record = db.get(TeamLineup, parent.id)
    data = json.loads(record.draft or record.published)
    data.update(id=parent.id, revision=parent.revision, draft=bool(record.draft),
                series=parent.service_series_id, day=parent.service_original_date)
    live = json.loads(record.published)['seats'] if record.published else []
    data['live'] = []
    data['live_team'] = parent.group_id
    data['slot'] = data.get('slot', 1)
    for seat in live:
        if seat.get('assignment'):
            row = db.get(DutyAssignment, seat['assignment'])
            seat['response'] = personal_response(row)
            data['live'].append(seat)
    return data


def apply(db, mid, series, day, change):
    config = settings(db, mid)
    check(db, mid, change, config)
    base = dict(department_id=mid, service_series_id=series, service_original_date=day)
    rows = list(db.scalars(select(DutyAssignment).filter_by(**base).where(
        DutyAssignment.state != "cancelled").with_for_update()))
    parents = [r for r in rows if r.purpose == "lineup"]
    parent = next((r for r in parents if slot_number(db, r) == change.slot), None)
    if any(r != parent and r.group_id == change.team for r in parents):
        raise HTTPException(409, "This team already has a line-up for this event")
    if (parent.revision if parent else 0) != change.revision:
        raise HTTPException(409, "Someone changed this line-up. Refresh to review it.")
    if change.publish and not any(s.person_id for s in change.seats):
        raise HTTPException(422, "Assign at least one member before publishing")
    if not parent:
        if any(r.group_id and r.purpose != "lineup" for r in rows):
            raise HTTPException(409, "A team assignment already exists for this date")
        parent = DutyAssignment(**base, group_id=change.team, purpose="lineup", label="Team", revision=0)
        db.add(parent)
        db.flush()
        db.add(TeamLineup(assignment_id=parent.id))
        db.flush()
    record = db.get(TeamLineup, parent.id)
    parent.revision += 1
    data = Template(team=change.team, seats=change.seats).model_dump()
    data['slot'] = change.slot
    if change.publish:
        previous = json.loads(record.published)['seats'] if record.published else []
        own = {s.get('assignment') for s in previous}
        current = {r.id: r for r in rows if r.id in own and r.purpose == "position"}
        if any(r.purpose == 'position' and r.id not in own and personal_response(r) != 'declined'
               and r.person_id in {s.person_id for s in change.seats} for r in rows):
            raise HTTPException(409, "Someone is already serving with another team for this event")
        if {key: personal_response(r) for key, r in current.items()} != change.responses:
            raise HTTPException(409, "Replies changed. Review the latest responses.")
        retained = set()
        for seat in data['seats']:
            if not seat['person_id']:
                continue
            match = next((s for s in previous if parent.group_id == change.team and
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
        record.published = json.dumps(data)
        record.draft = None
    else:
        record.draft = json.dumps(data)
    db.commit()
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
    from sqlalchemy import or_, tuple_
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
        DutyAssignment.state != 'cancelled', DutyAssignment.person_id.in_(members),
        or_(DutyAssignment.duty_date.between(first, finish.date()),
            tuple_(DutyAssignment.service_series_id, DutyAssignment.service_original_date).in_(list(events)))))
    busy = set()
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
            busy.add(row.person_id)
    return dict(absent=sorted(absent), busy=sorted(busy))


def retire(db, row):
    if row.purpose == 'position' and personal_response(row) != 'declined':
        from src.app.notifications.models import Notice
        from src.app.users.models.database.models import User
        for uid in db.scalars(select(User.id).where(User.person_id == row.person_id, User.enabled.is_(True))):
            db.add(Notice(user_id=uid, section='ministries', kind='roster_released',
                          target_type='roster_release', target_id=row.id))
    row.state = 'cancelled'
    row.revision += 1
    for reply in row.replies:
        reply.token_hash = None
        reply.delivery = 'obsolete'


def schedule_changed(db, occurrence, *, cancelled=False):
    rows = db.scalars(select(DutyAssignment).filter_by(
        service_series_id=occurrence.series_id, service_original_date=occurrence.original_date
    ).where(DutyAssignment.purpose.in_(('lineup', 'position')), DutyAssignment.state != 'cancelled')
        .order_by(DutyAssignment.id).with_for_update()).all()
    for row in rows:
        if cancelled:
            retire(db, row)
        elif row.purpose == 'lineup':
            row.revision += 1
        elif personal_response(row) != 'declined':
            row.revision += 1
            replies.publish_duty(db, row)
