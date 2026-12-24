from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.app.events import attendance as a
from src.app.groups.models.database.models import Group, GroupRole
from src.tests.events.test_events_services import db, events, _sunday_service, D


def test_mixed_count():
    reg = a.Register(marks=[], extra=[a.Extra(name="Pat")], anonymous=2, first=1, room=2)
    with pytest.raises(HTTPException):
        a.validate(reg, "both", [], True, False)
    reg.room = 3
    a.validate(reg, "both", [], True, False)


def test_register(db, events, monkeypatch):
    monkeypatch.setattr(a, "is_admin", lambda actor: actor.id == 1)
    monkeypatch.setattr(a, "has_global", lambda *_: True)
    actor = SimpleNamespace(person_id=None, id=1)
    s = _sunday_service(events, db, start_date=D(2020, 11, 1))
    args = (s.id, D(2020, 11, 1))
    save = a.Change(action="complete", version=0, register=a.Register(
        marks=[], room=5, extra=[a.Extra(name="Pat", first=True)], note="Meeting"))
    result = a.update(*args, save, events, actor)
    assert result["published"]["note"] == "Meeting"
    assert a.detail(s.id, D(2020, 11, 8), events, actor)["published"] is None
    with pytest.raises(HTTPException) as ex:
        a.update(*args, save, events, actor)
    assert ex.value.status_code == 409
    with pytest.raises(HTTPException) as ex:
        a.detail(*args, events, SimpleNamespace(person_id=None, id=4))
    assert ex.value.status_code == 403


def test_leader_helper_and_snapshot(db, events, monkeypatch):
    monkeypatch.setattr(a, "is_admin", lambda actor: False)
    monkeypatch.setattr(a, "has_global", lambda *_: False)
    person = a.Person(first_name="Alex")
    group = Group(name="Study")
    helper = a.User(enabled=True)
    db.add_all([person, group, helper])
    db.flush()
    db.add(a.GroupMembership(group_id=group.id, person_id=person.id,
                             role_id=db.query(GroupRole).filter_by(designation="main-leader").one().id))
    db.commit()
    leader = SimpleNamespace(person_id=person.id, id=helper.id + 2, enabled=True)
    s = _sunday_service(events, db, start_date=D(2020, 11, 1), group_id=group.id)
    args = (s.id, D(2020, 11, 1))
    a.update(*args, a.Change(action="helpers", version=0, helpers=[helper.id]), events, leader)
    change = a.Change(action="complete", version=1, confirm_zero=True, register=a.Register(marks=[3]))
    with pytest.raises(HTTPException) as exc:
        a.update(*args, change, events, helper)
    assert exc.value.status_code == 409
    db.rollback()
    change.member_ids = [person.id]
    result = a.update(*args, change, events, helper)
    assert result["published"]["marks"] == [3]
    assert a.meetings(D(2020,11,8), events, helper)[0]["members"][0]["name"] == "Alex"
    a.update(*args, a.Change(action="helpers", version=2), events, leader)
    assert not a.meetings(D(2020,11,8), events, helper)


def test_membership_gap_is_not_an_absence(db):
    person = a.Person(first_name="Alex")
    group = Group(name="Study")
    db.add_all([person, group])
    db.flush()
    db.add(a.GroupMembership(group_id=group.id, person_id=person.id,
                             date_joined=D(2025, 1, 1), current_period_start=D(2025, 6, 1),
                             previous_periods=[{"start":"2025-01-01", "end":"2025-04-01"}]))
    db.flush()
    assert a.roster(db, group.id, D(2025, 3, 1))
    assert not a.roster(db, group.id, D(2025, 5, 1))
    assert a.roster(db, group.id, D(2025, 7, 1))


def test_linking_and_correction_preserve_original_report(db, events, monkeypatch):
    monkeypatch.setattr(a, "is_admin", lambda actor: True)
    monkeypatch.setattr(a, "has_global", lambda *_: True)
    actor = SimpleNamespace(person_id=None, id=1)
    series = _sunday_service(events, db, start_date=D(2020, 11, 1))
    args = (series.id, D(2020, 11, 1))
    reg = a.Register(marks=[], room=3, anonymous=1, extra=[a.Extra(name="Pat", first=True)])
    first = a.update(*args, a.Change(action="complete", version=0, register=reg), events, actor)
    visitor = first["published"]["extra"][0]["visitor_id"]
    link = a.Link(name="Pat Example")
    result = a.convert(*args, visitor, link, events, actor)
    assert a.convert(*args, visitor, link, events, actor) == result
    assert db.get(a.Person, result["id"]).lifecycle_status == "visitor"
    assert a.detail(*args, events, actor)["published"] == first["published"]
    reg.extra[0].visitor_id = visitor
    reg.note = "Corrected meeting note"
    draft = a.update(*args, a.Change(action="save", version=1, register=reg), events, actor)
    assert draft["published"]["note"] == ""
    assert draft["draft"]["note"] == reg.note
    restored = a.update(*args, a.Change(action="discard", version=2), events, actor)
    assert restored["draft"] is None
    assert restored["published"] == first["published"]


def test_retroactive_enable_is_for_one_date_only(db, events, monkeypatch):
    monkeypatch.setattr(a, "is_admin", lambda actor: True)
    monkeypatch.setattr(a, "has_global", lambda *_: True)
    actor = SimpleNamespace(person_id=None, id=1)
    s = _sunday_service(events, db, start_date=D(2020, 11, 1), attendance_mode="off")
    a.update(s.id, D(2020, 11, 1), a.Change(action="enable", version=0), events, actor)
    assert a.detail(s.id, D(2020, 11, 1), events, actor)["mode"] == "both"
    assert a.detail(s.id, D(2020, 11, 8), events, actor)["mode"] == "off"


def test_outstanding_shows_only_unfinished_meeting_links(db, events, monkeypatch):
    monkeypatch.setattr(a, "is_admin", lambda actor: True)
    monkeypatch.setattr(a, "has_global", lambda *_: True)
    actor = SimpleNamespace(person_id=None, id=1, enabled=True)
    today = a.datetime.now(a.tz).date()
    day = today - a.timedelta(days=today.weekday() + 1)
    s = _sunday_service(events, db, start_date=day, attendance_mode="off")
    assert not a.outstanding(events, actor)
    assert a.outstanding(events, actor, count_only=True) == {"count": 0}
    a.update(s.id, day, a.Change(action="enable", version=0), events, actor)
    link, = a.outstanding(events, actor)
    assert a.outstanding(events, actor, count_only=True) == {"count": 1}
    assert link["date"] == day
    assert set(link) == {"key", "title", "date", "time", "group_id"}
    a.update(s.id, day, a.Change(action="complete", version=1, register=a.Register(
        marks=[], room=5, note="Private")), events, actor)
    assert not a.outstanding(events, actor)
    assert a.outstanding(events, actor, count_only=True) == {"count": 0}
