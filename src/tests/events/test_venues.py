from datetime import date, datetime
from io import BytesIO

from fastapi import Depends, FastAPI
from PIL import Image
from sqlalchemy.orm import Session

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import enforce_access
from src.app.church.models.database.models import Church
from src.app.events.models.database.models import EventType
from src.app.events.routers import event
from src.app.groups.models.database.models import Group
from src.app.groups.routers import group
from src.app.people.models.database.models import Address, PeopleAddress
from src.app.venues.models import Venue
from src.app.venues.router import router
from src.app.website.router import public_router
from src.tests.users.test_account_lifecycle import TestPortal, portal, sign_in


FIRST = "2029-02-04"
SECOND = "2029-02-11"


def setup(portal):
    portal_client, engine, (_, lydia, maya, _), _ = portal
    app = FastAPI()
    app.dependency_overrides = portal_client.app.dependency_overrides
    for route in (router, event.router, group.router, public_router):
        app.include_router(route, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(portal_client, "admin@example.com")
    other, _ = sign_in(portal_client, "maya@example.com")
    with Session(engine) as db:
        event_type = EventType(name="Bible study", default_location="address")
        study = Group(name="Tuesday study")
        extra = Group(name="Another group")
        address = Address(type="home", street="Private Test Road", street_number="17", city="Midrand")
        church = Church(name="Test church", created=datetime.now(), address=Address(street="Chapel Way"))
        db.add_all([event_type, study, extra, address, church])
        db.flush()
        db.add(PeopleAddress(person_id=lydia, address_id=address.id))
        viewer = Role(key="event-test", name="Event test", name_key="event test",
                      grants=[RoleGrant(permission="events.view", scope="global"),
                              RoleGrant(permission="events.create", scope="global")])
        db.add(viewer)
        db.flush()
        db.add(PersonRole(role_id=viewer.id, person_id=maya))
        refs = (event_type.id, study.id, extra.id)
        db.commit()
    return TestPortal(app), engine, admin, other, lydia, refs


def test_home_link_resolution_and_visibility(portal):
    c, engine, admin, other, lydia, (kind, study, _) = setup(portal)
    assert c.get("/venues").status_code == 401
    assert {v["address_source"] for v in c.get("/venues", headers=admin).json()} == {"church", "online"}
    assert c.get("/venues/people", params={"search": "Lydia"}, headers=other).status_code == 403
    assert c.get("/venues/people", params={"search": "Lydia Example"}, headers=admin).json() == [
        {"id": lydia, "name": "Lydia Example", "address": "17 Private Test Road, Midrand"}
    ]
    payload = {"name": "Test home", "address_source": "person", "person_id": lydia}
    assert c.post("/venues", headers=other, json=payload).status_code == 403
    created = c.post("/venues", params={"group_id": study}, headers=admin, json=payload)
    assert created.status_code == 201, created.text
    venue_id = created.json()["id"]
    assert c.get(f"/groups/{study}", headers=admin).json()["venue_ids"] == [venue_id]
    assert all(v["id"] != venue_id for v in c.get("/venues", headers=other).json())
    restricted = c.get("/venues", params={"group_id": study}, headers=other).json()
    assert next(v for v in restricted if v["id"] == venue_id)["address"] is None

    event = {"title": "Study", "event_type_id": kind, "group_id": study, "venue_id": venue_id, "start_date": FIRST,
             "website_public": True}
    made = c.post("/events", headers=admin, json=event)
    assert made.status_code == 201, made.text
    assert c.post("/events", headers=other, json={**event, "group_id": None}).status_code == 403
    series_id = made.json()["id"]
    detail = f"/events/occurrences/{series_id}/{FIRST}"
    assert c.get(detail, headers=admin).json()["venue"]["address"] == "17 Private Test Road, Midrand"
    assert c.get(detail, headers=other).json()["venue"]["address"] is None
    with Session(engine) as db:
        row = db.get(Venue, venue_id)
        assert row.person_id == lydia and row.address is None
        db.query(Address).filter_by(street="Private Test Road").one().street = "Updated Test Road"
        db.commit()
    assert c.get(detail, headers=admin).json()["venue"]["address"] == "17 Updated Test Road, Midrand"
    # Public event serialization never projects the reusable venue or directory address.
    from src.app.website.service import public_events
    with Session(engine) as db:
        exported = public_events(db, months=2, now=datetime(2029, 2, 1))
        assert exported and "venue" not in exported[0] and "Test Road" not in str(exported)


def test_group_venue_whitelist_and_single_occurrence_override(portal):
    c, _, headers, _, _, (kind, study, other_study) = setup(portal)
    home = c.post("/venues", headers=headers, params={"group_id": study},
                  json={"name": "Coffee shop", "address_source": "manual", "address": "Sample High Street"}).json()
    other = c.post("/venues", headers=headers, params={"group_id": other_study},
                   json={"name": "Town hall", "address_source": "manual", "address": "Town Square"}).json()
    home_id, other_id = home["id"], other["id"]
    event = {"title": "Study", "event_type_id": kind, "group_id": study, "start_date": FIRST,
             "recurrence": {"frequency": "weekly", "weekdays": ["SU"]}}
    assert c.post("/events", headers=headers, json={**event, "venue_id": other_id}).status_code == 400
    assert c.post("/events", headers=headers, json={**event, "venue_id": -1}).status_code == 400
    group_path = f"/groups/{study}"
    assert c.patch(group_path, headers=headers, json={"venue_ids": [home_id, -1]}).json()["venue_ids"] == [-1, home_id]
    made = c.post("/events", headers=headers, json={**event, "venue_id": home_id})
    assert made.status_code == 201, made.text
    sid = made.json()["id"]
    first = f"/events/occurrences/{sid}/{FIRST}"
    second = f"/events/occurrences/{sid}/{SECOND}"
    online = c.patch(first, headers=headers, json={"venue_id": -1, "location": {"online_url": "https://example.org/meet"}})
    assert online.status_code == 200, online.text
    assert online.json()["venue"]["address_source"] == "online"
    assert online.json()["venue_override"] is True
    assert online.json()["location"]["online_url"] == "https://example.org/meet"
    assert c.get(second, headers=headers).json()["venue_id"] == home_id
    assert c.patch(first, headers=headers, json={"venue_id": other_id}).status_code == 400
    assert c.patch(group_path, headers=headers, json={"venue_ids": [home_id]}).status_code == 409
    assert c.patch(first, headers=headers, json={"venue_id": 0}).json()["venue"]["address"] == "Chapel Way"
    reset = c.patch(first, headers=headers, json={"venue_id": None, "location": None}).json()
    assert (reset["venue_id"], reset["venue_override"]) == (home_id, False)

    # Moving the owner and supplying an allowed new default clears previous overrides, atomically.
    assert c.patch(first, headers=headers, json={"venue_id": -1}).status_code == 200
    moved = c.request("PUT", f"/events/series/{sid}", headers=headers, json={"group_id": other_study, "venue_id": other_id})
    assert moved.status_code == 200, moved.text
    assert c.get(first, headers=headers).json()["venue_id"] == other_id


def test_legacy_locations_and_uploaded_pictures(portal):
    c, _, admin, other, _, (kind, _, _) = setup(portal)
    legacy = c.post("/events", headers=admin, json={
        "title": "Legacy location", "event_type_id": kind, "start_date": date.fromisoformat(FIRST).isoformat(),
        "location": {"venue": "Old free-text venue"},
    })
    assert legacy.status_code == 201, legacy.text
    assert legacy.json()["location"]["venue"] == "Old free-text venue"
    assert legacy.json()["venue_id"] is None
    created = c.post("/venues", headers=admin, json={"name": "Hall", "address_source": "manual", "address": "Sample Road"})
    assert created.status_code == 201, created.text
    path = f"/venues/{created.json()['id']}/image"
    assert c.post(path, headers=admin, files={"file": ("wrong.png", b"not an image", "image/png")}).status_code == 422
    buf = BytesIO()
    Image.new("RGB", (16, 16), "white").save(buf, "PNG")
    uploaded = c.post(path, headers=admin, files={"file": ("example.png", buf.getvalue(), "image/png")})
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["has_image"] is True
    assert c.get(path).status_code == 401
    image = c.get(path, headers=other)
    assert image.status_code == 200
    assert image.headers["content-type"] == "image/webp"
    assert image.headers["cache-control"] == "private, no-store"


def test_a_study_leader_can_create_a_venue_for_their_own_group_only(portal):
    from sqlalchemy import select

    from src.app.departments.models.database.models import Department
    from src.app.groups.models.database.models import GroupMembership, GroupRole
    from src.app.seed import ReferenceSeed

    c, engine, admin, leader, lydia, (_, study, other_study) = setup(portal)
    _, _, (_, _, maya, _), _ = portal
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        ministry = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        db.get(Group, study).department_id = ministry.id
        lead_role = db.scalar(select(GroupRole).where(GroupRole.designation == "main-leader"))
        member_role = db.scalar(select(GroupRole).where(GroupRole.name == "Member"))
        db.add_all([
            GroupMembership(group_id=study, person_id=maya, role_id=lead_role.id),
            GroupMembership(group_id=study, person_id=lydia, role_id=member_role.id),
        ])
        db.commit()

    home = {"name": "Member home", "address_source": "person", "person_id": lydia}
    assert c.post("/venues", headers=leader, json=home).status_code == 403
    assert c.post("/venues", params={"group_id": other_study}, headers=leader, json=home).status_code == 403
    search = c.get("/venues/people", params={"group_id": study, "search": "Lydia"}, headers=leader)
    assert search.status_code == 200 and search.json()[0]["id"] == lydia
    create = c.post("/venues", params={"group_id": study}, headers=leader, json=home)
    assert create.status_code == 201, create.text
    venue_id = create.json()["id"]
    assert c.get(f"/groups/{study}", headers=admin).json()["venue_ids"] == [venue_id]
    assert c.request("PUT", f"/venues/{venue_id}", headers=leader, json=home).status_code == 403



def test_named_church_venue_follows_the_church_address(portal):
    c, engine, admin, _, _, (kind, study, _) = setup(portal)
    hall = {"name": "Chapel Hall", "address_source": "church"}
    assert c.post("/venues", headers=admin, json={**hall, "address": "Independent Address"}).status_code == 422
    created = c.post("/venues", params={"group_id": study}, headers=admin, json=hall)
    assert created.status_code == 201, created.text
    venue_id = created.json()["id"]
    assert venue_id > 0 and created.json()["address"] == "Chapel Way"
    with Session(engine) as db:
        db.query(Church).one().address.street = "Updated Chapel Way"
        assert db.get(Venue, venue_id).address is None
        db.commit()
    result = c.post("/events", headers=admin, json={
        "title": "Group study", "event_type_id": kind, "start_date": FIRST, "group_id": study, "venue_id": venue_id,
    })
    assert result.status_code == 201, result.text
    assert result.json()["venue"]["address"] == "Updated Chapel Way"
    assert c.request("PUT", "/venues/0", headers=admin, json=hall).status_code == 404


def test_create_returns_first_openable_date_for_a_group_series(portal):
    client, _, admin, _, _, (event_type, group_id, _) = setup(portal)
    payload = {
        "title": "Thursday study",
        "event_type_id": event_type,
        "group_id": group_id,
        "venue_id": 0,
        "start_date": "2026-11-02",
        "recurrence": {"frequency": "weekly", "weekdays": ["TH"], "until": "2026-11-09"},
    }
    response = client.post("/events", json=payload, headers=admin)
    assert response.status_code == 201, response.text
    series = response.json()
    assert series["start_date"] == "2026-11-02"
    assert series["first_occurrence_date"] == "2026-11-05"
    detail = client.get(f"/events/occurrences/{series['id']}/{series['first_occurrence_date']}", headers=admin)
    assert detail.status_code == 200, detail.text
    assert detail.json()["venue"]["id"] == 0

    once = client.post("/events", json={**payload, "recurrence": None}, headers=admin)
    assert once.status_code == 201, once.text
    assert once.json()["first_occurrence_date"] == "2026-11-02"

    empty = client.post("/events", json={
        **payload, "recurrence": {"frequency": "weekly", "weekdays": ["TH"], "until": "2026-11-03"},
    }, headers=admin)
    assert empty.status_code == 201, empty.text
    assert empty.json()["first_occurrence_date"] is None
