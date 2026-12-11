import datetime as dt
from types import SimpleNamespace

import pytest
from fastapi import Response
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import rule
from src.app.access.service import bootstrap_superadmin
from src.app.database import Base
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.database.models import EventOccurrence, EventSeries, EventType
from src.app.events.services.eventService import EventService
from src.app.groups.models.database.models import Group
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.search.router import global_search
from src.app.sermons.models import Sermon
from src.app.users.models.database.models import User
from src.app.users.models.login import TokenData
from src.app.worship.models.database.models import Song


@pytest.fixture
def search_context():
    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        admin = User(email="admin@flocki.org", first_name="Demo", last_name="Admin", password="test")
        leader = Person(first_name="Ada", last_name="Mercy")
        preacher = Person(first_name="Jean", last_name="Mercy")
        db.add_all([admin, leader, preacher])
        db.commit()
        bootstrap_superadmin(db)
        for person, key in ((leader, "service-leader"), (preacher, "preacher")):
            role = db.scalar(select(Role).where(Role.key == key))
            db.add(PersonRole(person_id=person.id, role_id=role.id))
        db.add_all([
            Group(name="Mercy Group"),
            Group(name="Mercy Archived", archived_at=dt.datetime(2026, 1, 1)),
            Song(id=1, name="His Mercy Is More", code="H3"),
            Sermon(title="Mercy for all", passage="Luke 10", preacher_id=preacher.id, manuscript="Secret manuscript"),
            Sermon(title="Mercy for outsiders", passage="Luke 10", preacher_id=leader.id),
        ])
        db.commit()
        yield db, admin, leader, preacher


def run(db, term, person_id):
    return global_search(Response(), term, db, TokenData(person_id=person_id),
                         SimpleNamespace(list_occurrences=lambda *args, **kwargs: []))


def test_search_applies_module_and_own_sermon_access(search_context):
    db, admin, leader, preacher = search_context
    admin_hits = run(db, "Mercy", admin.person_id)
    assert {h.kind for h in admin_hits} == {"group", "person", "sermon", "song"}
    assert "Mercy Archived" not in {h.title for h in admin_hits}
    assert [h.title for h in run(db, "Mercy", leader.id)] == ["His Mercy Is More"]
    sermons = [h.title for h in run(db, "Mercy", preacher.id) if h.kind == "sermon"]
    assert sermons == ["Mercy for all"]


def test_search_has_no_public_route_and_doesnt_search_private_notes(search_context):
    db, admin, *_ = search_context
    assert rule("GET", "/search", "src.app.search.router") == "authenticated"
    assert run(db, "Secret manuscript", admin.person_id) == []
    assert run(db, "%%", admin.person_id) == []


def test_search_shows_small_context_without_exposing_private_fields(search_context):
    db, admin, leader, preacher = search_context
    song = db.get(Song, 1)
    song.song_key = "G"
    song.themes = ["Mercy", "Grace", "Forgiveness"]
    group = db.scalar(select(Group).where(Group.name == "Mercy Group"))
    group.meeting_day = "Wednesday"
    group.contact_email = "private@example.org"
    leader.preferred_name = "Maya"
    db.commit()

    hits = run(db, "Mercy", admin.person_id)
    by_title = {hit.title: hit for hit in hits}
    assert by_title["His Mercy Is More"].badge == "H3"
    assert by_title["His Mercy Is More"].subtitle == "Key G · Mercy · Grace"
    assert by_title["Maya Mercy"].subtitle == "Ada Mercy"
    assert by_title["Mercy for all"].subtitle == "Luke 10 · Jean Mercy"
    assert by_title["Mercy Group"].subtitle == "Wednesday"
    assert "private@example.org" not in repr(hits)
    assert not any(hit.kind in {"person", "group"} for hit in run(db, "Mercy", leader.id))

def test_search_matches_dated_service_themes_only_for_plan_readers(search_context):
    db, admin, leader, calendar_reader = search_context
    calendar_role = Role(key="calendar-reader", name="Calendar reader", name_key="calendar reader",
                         grants=[RoleGrant(permission="events.view", scope="global")])
    db.add(calendar_role)
    service_type = EventType(name="Sunday Service", has_order_of_service=True)
    db.add(service_type)
    db.flush()
    db.add(PersonRole(person_id=calendar_reader.id, role_id=calendar_role.id))
    start_date = dt.date.today() + dt.timedelta(days=2)
    series = EventSeries(title="Sunday Morning", event_type_id=service_type.id,
                         start_date=start_date, frequency="weekly")
    db.add(series)
    db.flush()
    grace_date = start_date + dt.timedelta(days=7)
    grace_again = start_date + dt.timedelta(days=14)
    moved = grace_date + dt.timedelta(days=1)
    db.add_all([
        EventOccurrence(series_id=series.id, original_date=start_date,
                        service_theme="Faith", plan_initialised=True),
        EventOccurrence(series_id=series.id, original_date=grace_date, moved_to_date=moved,
                        service_theme="Grace", plan_initialised=True),
        EventOccurrence(series_id=series.id, original_date=grace_again,
                        service_theme="Saved by Grace", plan_initialised=True),
        EventOccurrence(series_id=series.id, original_date=start_date + dt.timedelta(days=21),
                        service_theme="Grace", status="cancelled", plan_initialised=True),
    ])
    db.commit()
    events = EventService(EventDAO(db))

    def search(person, q):
        return global_search(Response(), q, db, TokenData(person_id=person.id), events)

    results = search(leader, "gRaCe")
    assert [(hit.kind, hit.original_date) for hit in results] == [
        ("service", grace_date), ("service", grace_again)
    ]
    assert results[0].subtitle.startswith(f"Theme: Grace · {moved:%a, %d %b %Y}")
    assert search(calendar_reader, "Grace") == []
    public_events = search(calendar_reader, "Sunday Morning")
    assert len(public_events) == 1
    assert public_events[0].kind == "event"
    assert "Theme:" not in public_events[0].subtitle
    assert len(search(admin, "Sunday Morning")) == 1
