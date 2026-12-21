import datetime

import pytest
from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app import geocoding
from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import enforce_access
from src.app.church.models.database.models import Church
from src.app.departments.models.database.models import Department
from src.app.departments.routers import department
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.database.models import EventType
from src.app.events.models.events import CreateEvent, RecurrenceInput
from src.app.events.routers import event
from src.app.events.services.eventService import EventService
from src.app.groups import member_maps
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Address, PeopleAddress, Person
from src.app.seed import ReferenceSeed
from src.app.venues.models import Venue
from src.app.venues.service import CHURCH_VENUE_ID, ONLINE_VENUE_ID
from src.tests.users.test_account_lifecycle import portal, sign_in


def mount(client, *routers):
    for router in routers:
        client.app.include_router(router, dependencies=[Depends(enforce_access)])


def grant(db, person_id, key, *grants):
    role = Role(key=key, name=key, name_key=key, grants=[RoleGrant(permission=p, scope="global") for p in grants])
    db.add(role)
    db.flush()
    db.add(PersonRole(person_id=person_id, role_id=role.id))


def type_id(db, name):
    return db.scalar(select(EventType.id).where(EventType.name == name))


def test_default_event_type_links_apply_once_and_stay_editable(portal):
    client, engine, _, _ = portal
    mount(client, department.router, event.router)
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        study = db.scalar(select(Department.id).where(Department.ministry_key == "bible-study"))
        bible, prayer = type_id(db, "Bible Study"), type_id(db, "Prayer Meeting")
    admin, _ = sign_in(client, "admin@example.com")

    linked = client.get(f"/departments/{study}/event-types", headers=admin)
    assert linked.status_code == 200, linked.text
    assert [(row["id"], row["default_link"]) for row in linked.json()] == [(bible, True)]
    types = {row["name"]: row for row in client.get("/events/types", headers=admin).json()}
    assert types["Bible Study"]["ministry_ids"] == [study]
    assert types["Bible Study"]["ministries"][0]["id"] == study
    assert types["Bible Study"]["default_ministry_keys"] == ["bible-study"]
    assert "worship" in types["Sunday Service"]["default_ministry_keys"]

    assert client.request("PUT", f"/departments/{study}/event-types", headers=admin, json={"event_type_ids": []}).json() == []
    with Session(engine) as db:
        ReferenceSeed(db).seed()
    assert client.get(f"/departments/{study}/event-types", headers=admin).json() == []
    assert client.request("PUT", f"/departments/{study}/event-types", headers=admin,
                      json={"event_type_ids": [999999]}).status_code == 404

    created = client.post("/departments", headers=admin, json={"name": "Prayer team", "ministry_type": "prayer"})
    assert created.status_code == 201, created.text
    prayer_ministry = created.json()["id"]
    assert created.json()["event_type_ids"] == [prayer]
    updated = client.request("PUT", f"/events/types/{prayer}", headers=admin, json={"ministry_ids": [study, prayer_ministry]})
    assert updated.status_code == 200, updated.text
    assert sorted(updated.json()["ministry_ids"]) == sorted([study, prayer_ministry])
    assert [row["id"] for row in client.get(f"/departments/{study}/event-types", headers=admin).json()] == [prayer]
    assert client.request("PUT", f"/events/types/{prayer}", headers=admin, json={"ministry_ids": [999999]}).status_code == 400
    assert client.request("PUT", f"/events/types/{prayer}", headers=admin, json={"ministry_ids": []}).json()["ministry_ids"] == []

    new_type = client.post("/events/types", headers=admin, json={"name": "Lunch", "ministry_ids": [study]})
    assert new_type.status_code == 201, new_type.text
    assert new_type.json()["ministry_ids"] == [study] and new_type.json()["default_ministry_keys"] == []


def test_series_can_be_listed_for_a_ministry_and_a_date_range(portal):
    client, engine, _, _ = portal
    mount(client, event.router)
    today = datetime.date.today()
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        study = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        other = Department(name="Hospitality", ministry_key="hospitality")
        db.add(other)
        db.flush()
        group = Group(name="Tuesday", department_id=study.id)
        db.add(group)
        db.commit()
        service = EventService(EventDAO(db))
        weekly = RecurrenceInput(frequency="weekly", weekdays=[])
        by_type = service.create(CreateEvent(event_type_id=type_id(db, "Bible Study"), title="Study",
                                             start_date=today, recurrence=weekly)).id
        by_group = service.create(CreateEvent(event_type_id=type_id(db, "Social / Community"), title="Braai",
                                              start_date=today, group_id=group.id)).id
        service.create(CreateEvent(event_type_id=type_id(db, "Social / Community"), title="Picnic", start_date=today))
        study_id, other_id = study.id, other.id
    admin, _ = sign_in(client, "admin@example.com")

    series = client.get("/events/series", headers=admin, params={"department_id": study_id})
    assert series.status_code == 200, series.text
    assert sorted(row["id"] for row in series.json()) == sorted([by_type, by_group])
    assert client.get("/events/series", headers=admin, params={"department_id": other_id}).json() == []
    window = dict(start=today.isoformat(), end=(today + datetime.timedelta(days=13)).isoformat(),
                  department_id=study_id)
    dates = client.get("/events", headers=admin, params=window).json()
    assert {row["series_id"] for row in dates} == {by_type, by_group}
    assert sum(row["series_id"] == by_type for row in dates) == 2


class Reply:
    def __init__(self, status=200, results=()):
        self.status_code = status
        self.results = list(results)

    def json(self):
        return {"results": self.results}


@pytest.fixture
def lookups(monkeypatch):
    calls, replies = [], []

    def fake_get(url, *, params, timeout):
        calls.append(params)
        return replies.pop(0) if replies else Reply()

    monkeypatch.setattr(geocoding.settings, "flocki_geoapify_api_key", "test-key")
    monkeypatch.setattr(geocoding.settings, "flocki_geocode_requests_per_second", 1000)
    monkeypatch.setattr(geocoding.requests, "get", fake_get)
    monkeypatch.setattr(geocoding, "throttle", geocoding._Throttle())
    return calls, replies


def hit(kind, lat=-26.1, lon=28.05):
    return {"result_type": kind, "lat": lat, "lon": lon}


def test_saving_marks_addresses_and_lookup_keeps_only_street_level_points(portal, lookups):
    _, engine, (_, lydia, maya, noah), _ = portal
    calls, replies = lookups
    with Session(engine) as db:
        homes = [Address(type="home", street_number=number, street="Main Road", city="Johannesburg", country="ZA")
                 for number in ("1", "2", "3")]
        homes.append(Address(type="home", street="Quiet Lane", city="Johannesburg", country="ZA"))
        searched = Address(type="home", street="Searched Street", latitude=-26.2, longitude=28.0)
        work = Address(type="work", street="Office Park")
        db.add_all([*homes, searched, work])
        db.flush()
        assert [row.geocode_status for row in homes] == ["pending"] * 4
        assert searched.geocode_status == "supplied" and work.geocode_status == "pending"
        manual = Venue(name="Hall", address_source="manual", address="5 Hall Street, Johannesburg")
        db.add(manual)
        db.commit()
        assert manual.geocode_status == "pending"

        replies.extend([Reply(results=[hit("building")]), Reply(results=[hit("city")]),
                        Reply(results=[hit("street")]), Reply(results=[hit("street", -26.3, 28.3)]),
                        Reply(results=[hit("amenity", -26.4, 28.4)])])
        assert geocoding.run_batch(db) == 5
        assert all(params["apiKey"] == "test-key" for params in calls)
        assert calls[0]["housenumber"] == "1" and calls[0]["street"] == "Main Road"
        assert calls[-1]["text"] == "5 Hall Street, Johannesburg"
        statuses = [(row.geocode_status, row.latitude is not None) for row in homes]
        assert statuses == [("found", True), ("unmatched", False), ("unmatched", False), ("found", True)]
        assert manual.geocode_status == "found" and float(manual.latitude) == pytest.approx(-26.4)
        assert work.geocode_status == "pending", "Only addresses a map can show are looked up"
        assert float(searched.latitude) == pytest.approx(-26.2)

        homes[0].street_number = "11"
        db.commit()
        assert homes[0].latitude is None and homes[0].geocode_status == "pending"
        homes[1].street = "Other Road"
        homes[1].latitude, homes[1].longitude = -26.5, 28.5
        db.commit()
        assert homes[1].geocode_status == "supplied"
        manual.address_source, manual.address, manual.person_id = "person", None, lydia
        db.commit()
        assert manual.latitude is None and manual.geocode_status is None


def test_lookup_failures_back_off_and_rate_limits_pause_the_batch(portal, lookups):
    _, engine, _, _ = portal
    calls, replies = lookups
    with Session(engine) as db:
        first, second = (Address(type="home", street=f"{name} Street") for name in ("First", "Second"))
        db.add_all([first, second])
        db.commit()
        now = datetime.datetime(2026, 12, 21, 8)
        replies.extend([Reply(status=500), Reply(status=429)])
        assert geocoding.run_batch(db, now=now) == 1
        assert first.geocode_attempts == 1 and first.geocode_retry_at == now + datetime.timedelta(hours=2)
        assert second.geocode_status == "pending" and second.geocode_attempts == 0
        assert geocoding.run_batch(db, now=now) == 0, "Paused after the rate limit"
        assert len(calls) == 2

        geocoding.throttle.paused_until = None
        first.geocode_attempts = geocoding.MAX_ATTEMPTS - 1
        first.geocode_retry_at = None
        db.commit()
        replies.extend([Reply(status=500), Reply(results=[hit("building")])])
        geocoding.run_batch(db, now=now)
        assert first.geocode_status == "failed" and first.geocode_retry_at is None
        assert second.geocode_status == "found"


def test_lookups_are_off_without_a_key(portal, monkeypatch):
    _, engine, _, _ = portal
    monkeypatch.setattr(geocoding.settings, "flocki_geoapify_api_key", "")
    with Session(engine) as db:
        db.add(Address(type="home", street="Any Street"))
        db.commit()
        assert geocoding.run_batch(db) == 0
    assert geocoding.start_worker(lambda: None) is None


@pytest.fixture
def ministry(portal):
    """Bible study with two groups. Maya coordinates it without joining a group."""
    client, engine, (admin_id, lydia, maya, noah), _ = portal
    mount(client, member_maps.router, department.router, event.router)
    today = datetime.date.today()
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        study = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        study.address_map_enabled = True
        db.add(Church(name="Grace Church", created=datetime.datetime.now(), address=Address(type="church", street="Church Street",
                                                           latitude=-26.0, longitude=28.0)))
        tuesday, thursday = Group(name="Tuesday", department_id=study.id), Group(name="Thursday", department_id=study.id)
        db.add_all([tuesday, thursday])
        db.flush()
        archived = Person(first_name="Gone", last_name="Example", archived_at=datetime.datetime.now())
        quiet = Person(first_name="Quiet", last_name="Example", exclude_from_member_maps=True)
        db.add_all([archived, quiet])
        db.flush()
        for group, person in [(tuesday, lydia), (tuesday, archived.id), (tuesday, quiet.id), (thursday, noah)]:
            db.add(GroupMembership(group_id=group.id, person_id=person))
        for person, lat, lng in [(lydia, -26.111111, 28.111111), (archived.id, -26.2, 28.2), (quiet.id, -26.3, 28.3),
                                 (maya, -26.4, 28.4)]:
            db.add(PeopleAddress(person_id=person, address=Address(
                type="home", street="Private Street", latitude=lat, longitude=lng)))
        home = Venue(name="Lydia's home", address_source="person", person_id=lydia)
        hall = Venue(name="Community hall", address_source="manual", address="9 Hall Road",
                     latitude=-26.05, longitude=28.05)
        tuesday.venues = [home, hall]
        thursday.allow_online_venue = True
        db.commit()
        service = EventService(EventDAO(db))
        weekly = RecurrenceInput(frequency="weekly", weekdays=[])
        study_type = type_id(db, "Bible Study")
        series = {
            "home": service.create(CreateEvent(event_type_id=study_type, title="Tuesday study", start_date=today,
                                               group_id=tuesday.id, venue_id=home.id, recurrence=weekly)).id,
            "hall": service.create(CreateEvent(event_type_id=study_type, title="Hall night", start_date=today,
                                               group_id=tuesday.id, venue_id=hall.id, recurrence=weekly)).id,
            "rotating": service.create(CreateEvent(event_type_id=study_type, title="Thursday study", start_date=today,
                                                   group_id=thursday.id, venue_mode="rotating", recurrence=weekly)).id,
            "online": service.create(CreateEvent(event_type_id=study_type, title="Online study", start_date=today,
                                                 group_id=thursday.id, venue_id=ONLINE_VENUE_ID)).id,
            "church": service.create(CreateEvent(event_type_id=study_type, title="Church study", start_date=today,
                                                 venue_id=CHURCH_VENUE_ID)).id,
            "later": service.create(CreateEvent(event_type_id=study_type, title="Next year",
                                                start_date=today + datetime.timedelta(days=200))).id,
        }
        ids = dict(study=study.id, tuesday=tuesday.id, thursday=thursday.id, home=home.id, hall=hall.id)
    admin, _ = sign_in(client, "admin@example.com")
    coordinator = client.post(f"/departments/{ids['study']}/leaders", headers=admin, json={"person_id": maya})
    assert coordinator.status_code == 200, coordinator.text
    return client, engine, ids, series, admin


def test_exact_ministry_map_pins_members_and_venues(ministry):
    client, engine, ids, series, admin = ministry
    response = client.get(f"/member-maps/ministries/{ids['study']}", headers=admin)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    body = response.json()
    assert body["precision"] == "exact" and body["group"] is None
    names = [name for pin in body["people"] for name in pin["names"]]
    assert names == ["Lydia Example"], "Archived, opted-out and coordinator-only people stay off"
    assert body["people"][0]["latitude"] == pytest.approx(-26.111111)
    venues = {pin["name"]: pin for pin in body["venues"]}
    assert set(venues) == {"Lydia's home", "Community hall", "Church"}
    assert venues["Lydia's home"]["home"] and venues["Lydia's home"]["series_title"] == "Tuesday study"
    assert venues["Community hall"]["latitude"] == pytest.approx(-26.05)
    assert body["rotating_venues"][0]["series_title"] == "Thursday study"
    assert {row["name"] for row in body["rotating_venues"][0]["venues"]} >= {"Church", "Online"}
    assert [row["name"] for row in body["list_only"]] == ["Online"]
    assert "Next year" not in response.text
    assert body["unplaced_people"] == [{"id": body["unplaced_people"][0]["id"], "name": "Noah Example",
                                        "reason": "No home address"}]

    tuesday = client.get(f"/member-maps/ministries/{ids['study']}", headers=admin, params={"group_id": ids["tuesday"]})
    assert tuesday.json()["group"] == {"id": ids["tuesday"], "name": "Tuesday"}
    assert {pin["name"] for pin in tuesday.json()["venues"]} == {"Lydia's home", "Community hall"}
    assert client.get(f"/member-maps/ministries/{ids['study']}", headers=admin,
                      params={"group_id": 999999}).status_code == 404
    bare = client.get(f"/member-maps/groups/{ids['thursday']}", headers=admin, params={"show_venues": False}).json()
    assert bare["venues"] == [] and bare["rotating_venues"] == []


def test_area_viewers_get_areas_for_homes_and_exact_public_venues(ministry):
    client, engine, ids, series, admin = ministry
    maya, _ = sign_in(client, "maya@example.com")
    response = client.get(f"/member-maps/ministries/{ids['study']}", headers=maya)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["precision"] == "area" and body["people"] == []
    assert body["areas"] == [{"south": -26.12, "west": 28.11, "precision": "area", "members": ["Lydia Example"]}]
    assert {pin["name"] for pin in body["venues"]} == {"Community hall", "Church"}
    assert body["venue_areas"][0]["names"] == ["Private home"]
    rotating = body["rotating_venues"][0]["venues"]
    assert all(row["name"] != "Lydia's home" for row in rotating)
    for secret in ("Private Street", "26.111111", "Lydia's home", "Maya Example"):
        assert secret not in response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert client.get(f"/member-maps/groups/{ids['tuesday']}", headers=maya).json()["precision"] == "area"
    assert client.get("/member-maps/people", headers=maya).status_code == 403


def test_viewers_without_ministry_access_are_refused(portal):
    client, engine, (_, lydia, maya, _), _ = portal
    mount(client, member_maps.router, department.router)
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        study = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        study.address_map_enabled = True
        db.commit()
        study_id = study.id
    viewer, _ = sign_in(client, "maya@example.com")
    assert client.get(f"/member-maps/ministries/{study_id}", headers=viewer).status_code == 403
    assert client.get("/member-maps/ministries/999999", headers=viewer).status_code == 403
    with Session(engine) as db:
        grant(db, maya, "ministry-viewer", "departments.view")
        db.commit()
    assert client.get(f"/member-maps/ministries/{study_id}", headers=viewer).json()["precision"] == "area"
    admin, _ = sign_in(client, "admin@example.com")
    assert client.get("/member-maps/ministries/999999", headers=admin).status_code == 404


def test_people_map_uses_directory_filters_and_placement(portal):
    client, engine, (_, lydia, maya, noah), _ = portal
    mount(client, member_maps.router)
    with Session(engine) as db:
        for person, lat, extra in [(lydia, -26.1, dict(nationality="South African", baptism_date=datetime.date(2020, 5, 1))),
                                   (maya, None, dict(nationality="south african", baptism_date=datetime.date(2010, 1, 1))),
                                   (noah, -26.2, dict(nationality="Kenyan"))]:
            row = db.get(Person, person)
            for key, value in extra.items():
                setattr(row, key, value)
            db.add(PeopleAddress(person_id=person, address=Address(type="home", street="Road", latitude=lat,
                                                                    longitude=None if lat is None else 28.1)))
        db.commit()
    admin, _ = sign_in(client, "admin@example.com")
    everyone = client.get("/member-maps/people", headers=admin).json()
    assert everyone["precision"] == "exact"
    filtered = client.get("/member-maps/people", headers=admin, params={"nationality": "South African"}).json()
    assert [name for pin in filtered["people"] for name in pin["names"]] == ["Lydia Example"]
    assert [row["name"] for row in filtered["unplaced_people"]] == ["Maya Example"]
    placed = client.get("/member-maps/people", headers=admin,
                        params={"nationality": "south african", "placed": True}).json()
    assert placed["unplaced_people"] == [] and len(placed["people"]) == 1
    missing = client.get("/member-maps/people", headers=admin, params={"placed": False}).json()
    assert missing["people"] == [] and "Maya Example" in [row["name"] for row in missing["unplaced_people"]]
    baptised = client.get("/member-maps/people", headers=admin,
                          params={"baptism_date_from": "2015-01-01", "baptism_date_to": "2021-01-01"}).json()
    assert [name for pin in baptised["people"] for name in pin["names"]] == ["Lydia Example"]
    assert client.get("/member-maps/people", headers=admin,
                      params={"baptism_date_from": "2021-01-01", "baptism_date_to": "2015-01-01"}).status_code == 422
    with_venues = client.get("/member-maps/people", headers=admin, params={"show_venues": True}).json()
    assert "venues" in with_venues and with_venues["venues"] == []


def test_planning_map_limits_directory_and_separates_attendance(ministry):
    from src.app.events.models.database.models import EventOccurrence
    client, engine, ids, series, admin = ministry
    path = f"/member-maps/ministries/{ids['study']}"
    plan = path + "/study-planning"
    maya, _ = sign_in(client, "maya@example.com")
    assert client.get(plan, headers=maya).status_code == 403
    assert client.get(plan, headers=admin, params={"period": 181}).status_code == 422
    assert client.get(path, headers=admin).json()["study_planning"]
    assert "study_planning" not in client.get(path, headers=maya).json()
    with Session(engine) as db:
        guest = db.scalar(select(Person).where(Person.first_name == "Maya"))
        guest.lifecycle_status = "regular_attender"
        lydia = db.scalar(select(Person).where(Person.first_name == "Lydia"))
        lydia.membership_status = "member"
        grant(db, guest.id, "planning", "people.view", "addresses.view", "groups.view")
        today = datetime.date.today()
        for key in ["home", "hall"]:
            db.add(EventOccurrence(series_id=series[key], original_date=today,
                                   attendance_group=ids["tuesday"], attendance_version=1,
                                   attendance_data={"members": [{"id": lydia.id}],
                                                    "published": {"marks": [2], "note": "Private note",
                                                                  "extra": [{"person_id": guest.id}]},
                                                    "draft": {"marks": [1]}}))
        db.commit()
    response = client.get(plan, headers=admin)
    assert response.status_code == 200, response.text
    assert "no-store" in response.headers["cache-control"]
    assert all(x not in response.text for x in ("Private Street", "Quiet", "Gone", "Private note"))
    data = response.json()
    people = {p["name"].split()[0]: p for p in data["people"]}
    assert people["Lydia"]["membership"] == "member"
    assert people["Lydia"]["group_ids"] == [ids["tuesday"]]
    assert people["Lydia"]["attendance"] == "none"
    assert people["Maya"]["attendance"] == "present" and not people["Maya"]["group_ids"]
    assert people["Noah"]["latitude"] is None and people["Noah"]["attendance"] == "unknown"
    assert any(v["group_id"] == ids["tuesday"] and not v["option"] for v in data["venues"])
    assert any(v["group_id"] == ids["thursday"] and v["option"] for v in data["venues"])
    limited = client.get(plan, headers=maya).json()
    assert not limited["attendance_available"] and all(p["attendance"] is None for p in limited["people"])
    with Session(engine) as db:
        row = db.scalar(select(EventOccurrence).where(EventOccurrence.series_id == series["hall"]))
        row.attendance_data = {"draft": {"marks": [2]}}
        db.commit()
    assert next(p for p in client.get(plan, headers=admin).json()["people"]
                if p["name"].startswith("Lydia"))["attendance"] == "unknown"
