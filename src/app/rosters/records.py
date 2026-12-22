"""Relational roster records. The pre-upgrade JSON is only read during migration."""
import json
from sqlalchemy import select, delete
from . import models as m


def log(db, duty, action, person=None):
    db.add(m.RosterHistory(ministry_id=duty.department_id, duty_id=duty.id,
                          series=duty.service_series_id, day=duty.service_original_date or duty.duty_date,
                          actor_id=db.info.get("notification_actor"), person_id=person or duty.person_id,
                          label=duty.label, action=action))


def write_settings(db, mid, data):
    for model in (m.DefaultSeat, m.Capability, m.Position, m.Requirement):
        query = delete(model).where(model.ministry_id == mid)
        if model is m.Requirement:
            query = query.where(model.series.is_(None))
        db.execute(query)
    for i, p in enumerate(data.positions):
        db.add(m.Position(ministry_id=mid, name=p.name, ordering=i))
    db.flush()
    for p in data.positions:
        for pid in set(p.people):
            db.add(m.Capability(ministry_id=mid, position=p.name, person_id=pid))
    for t in data.templates:
        for i, s in enumerate(t.seats):
            db.add(m.DefaultSeat(ministry_id=mid, team=t.team, ordinal=i, **s.model_dump()))
    for r in data.requirements:
        db.add(m.Requirement(ministry_id=mid, **r.model_dump()))
    db.merge(m.RosterPreferences(ministry_id=mid, revision=data.revision, settings=json.dumps(data.duties)))
    db.flush()


def save(db, parent, phase, data=None):
    db.execute(delete(m.LineupSeat).where(m.LineupSeat.parent == parent, m.LineupSeat.phase == phase))
    if data:
        for i, seat in enumerate(data['seats']):
            db.add(m.LineupSeat(parent=parent, phase=phase, ordinal=i, slot=data.get('slot', 1),
                               team=data['team'], **seat))
    db.flush()


def read(db, parent, phase):
    seats = list(db.scalars(select(m.LineupSeat).filter_by(parent=parent, phase=phase)
                            .order_by(m.LineupSeat.ordinal)))
    if seats:
        return dict(team=seats[0].team, slot=seats[0].slot,
                    seats=[dict(position=s.position, person_id=s.person_id, assignment=s.assignment) for s in seats])


def upgrade(connection):
    from sqlalchemy.orm import Session
    from .lineups import Settings
    with Session(bind=connection) as db:
        for row in list(db.scalars(select(m.RosterPreferences))):
            if isinstance(json.loads(row.settings), dict):
                write_settings(db, row.ministry_id, Settings.model_validate_json(row.settings))
        for row in db.scalars(select(m.TeamLineup)):
            for phase in ('draft', 'published'):
                if getattr(row, phase):
                    save(db, row.assignment_id, phase, json.loads(getattr(row, phase)))
                    setattr(row, phase, None)
        db.flush()
        db.commit()
