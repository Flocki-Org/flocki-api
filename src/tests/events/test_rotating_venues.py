from datetime import datetime

from sqlalchemy.orm import Session

from src.app.website.service import public_events
from src.tests.events.test_venues import FIRST, SECOND, setup
from src.tests.users.test_account_lifecycle import portal


def test_rotating_group_series_lists_options_without_confirming_any_venue(portal):
    client, engine, admin, viewer, person_id, (event_type, group_id, _) = setup(portal)
    home = client.post("/venues", params={"group_id": group_id}, headers=admin, json={
        "name": "Study host", "address_source": "person", "person_id": person_id,
    }).json()["id"]
    cafe = client.post("/venues", params={"group_id": group_id}, headers=admin, json={
        "name": "Coffee shop", "address_source": "manual", "address": "123 Public Place",
    }).json()["id"]
    payload = {
        "title": "Rotating study", "event_type_id": event_type, "group_id": group_id,
        "start_date": FIRST, "recurrence": {"frequency": "weekly"},
        "venue_mode": "rotating", "location": {"use_church_address": True},
        "website_public": True,
    }
    created = client.post("/events", headers=admin, json=payload)
    assert created.status_code == 201, created.text
    series = created.json()
    assert series["venue_mode"] == "rotating"
    assert series["venue_id"] is None and series["venue"] is None
    assert not series["location"]["use_church_address"]  # no legacy Church fallback
    assert [v["id"] for v in series["possible_venues"]] == [0, cafe, home]
    assert series["possible_venues"][-1]["address"] is None
    assert series["possible_venues"][-1]["person_id"] is None
    first = f"/events/occurrences/{series['id']}/{FIRST}"
    second = f"/events/occurrences/{series['id']}/{SECOND}"
    assert client.get(first).status_code == 401
    for path in (first, second, f"/events/series/{series['id']}"):
        event = client.get(path, headers=viewer).json()
        assert event["venue_id"] is None
        assert [v["id"] for v in event["possible_venues"]] == [0, cafe, home]
        assert not event["location"]["use_church_address"]

    # The public event feed must never include a venue candidate or private address.
    with Session(engine) as db:
        exported = public_events(db, months=2, now=datetime(2029, 2, 1))
    assert exported and "possible_venues" not in exported[0] and "Study host" not in str(exported)

    assert client.patch(first, headers=admin, json={"venue_id": -1}).status_code == 400
    outsider = client.post("/venues", headers=admin, json={
        "name": "Not a group venue", "address_source": "manual", "address": "1 Example Street",
    }).json()["id"]
    assert client.patch(first, headers=admin, json={"venue_id": outsider}).status_code == 400
    confirmed = client.patch(first, headers=admin, json={"venue_id": home})
    assert confirmed.status_code == 200, confirmed.text
    assert confirmed.json()["venue_id"] == home and confirmed.json()["venue_override"]
    assert client.get(first, headers=admin).json()["venue"]["address"] == "17 Private Test Road, Midrand"
    assert client.get(first, headers=viewer).json()["venue"]["address"] is None
    assert client.get(second, headers=viewer).json()["venue_id"] is None

    # Series editors send a null venue; they must not erase another date's confirmation.
    updated = client.request("PUT", f"/events/series/{series['id']}", headers=admin, json={
        "venue_mode": "rotating", "venue_id": None,
        "location": {"venue": "Not a real choice"}, "title": "Study group",
    })
    assert updated.status_code == 200, updated.text
    assert client.get(first, headers=viewer).json()["venue_id"] == home
    cleared = client.patch(first, headers=admin, json={"venue_id": None})
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["venue_id"] is None and not cleared.json()["venue_override"]

    group_changed = client.patch(f"/groups/{group_id}", headers=admin, json={"venue_ids": [home, -1]})
    assert group_changed.status_code == 200, group_changed.text
    assert [v["id"] for v in client.get(first, headers=viewer).json()["possible_venues"]] == [0, -1, home]
    online = client.patch(first, headers=admin, json={"venue_id": -1, "location": {"online_url": "https://example.org/study"}})
    assert online.status_code == 200, online.text
    assert online.json()["location"]["online_url"] == "https://example.org/study"
    cleared_online = client.patch(first, headers=admin, json={"venue_id": None})
    assert cleared_online.status_code == 200, cleared_online.text
    assert cleared_online.json()["location"]["online_url"] is None


def test_rotating_mode_requires_group_recurrence_and_no_fixed_venue(portal):
    client, _, admin, _, _, (event_type, group_id, _) = setup(portal)
    payload = {
        "title": "Study", "event_type_id": event_type, "group_id": group_id,
        "start_date": FIRST, "recurrence": {"frequency": "weekly"}, "venue_mode": "rotating",
    }
    for invalid in ({"group_id": None}, {"recurrence": None}, {"venue_id": 0}):
        assert client.post("/events", headers=admin, json={**payload, **invalid}).status_code == 400
    created = client.post("/events", headers=admin, json=payload)
    assert created.status_code == 201, created.text
    series = f"/events/series/{created.json()['id']}"
    date = f"/events/occurrences/{created.json()['id']}/{FIRST}"
    assert client.request("PUT", series, headers=admin, json={"recurrence": None}).status_code == 400
    assert client.request("PUT", series, headers=admin, json={"group_id": None}).status_code == 400
    assert client.patch(date, headers=admin, json={"venue_mode": "fixed"}).status_code == 400
    fixed = client.request("PUT", series, headers=admin, json={"venue_mode": "fixed", "venue_id": 0})
    assert fixed.status_code == 200, fixed.text
    assert fixed.json()["possible_venues"] == []
    assert client.get(date, headers=admin).json()["venue_id"] == 0


def test_changing_following_dates_to_rotating_preserves_fixed_history_and_confirmations(portal):
    client, _, admin, _, _, (event_type, group_id, _) = setup(portal)
    venue_id = client.post("/venues", params={"group_id": group_id}, headers=admin, json={
        "name": "Other meeting venue", "address_source": "manual", "address": "1 Test Street",
    }).json()["id"]
    created = client.post("/events", headers=admin, json={
        "title": "Weekly study", "event_type_id": event_type, "group_id": group_id, "start_date": FIRST,
        "recurrence": {"frequency": "weekly"}, "venue_id": 0,
    })
    assert created.status_code == 201, created.text
    series_id = created.json()["id"]
    first = f"/events/occurrences/{series_id}/{FIRST}"
    second = f"/events/occurrences/{series_id}/{SECOND}"
    assert client.patch(second, headers=admin, json={"venue_id": venue_id}).status_code == 200

    changed = client.patch(second, headers=admin, json={
        "scope": "following", "venue_mode": "rotating", "venue_id": None,
        "location": {"use_church_address": True},
    })
    assert changed.status_code == 200, changed.text
    after = changed.json()
    assert after["series_id"] != series_id
    assert after["venue_mode"] == "rotating" and after["venue_id"] == venue_id
    assert client.get(first, headers=admin).json()["venue_mode"] == "fixed"
    assert client.get(first, headers=admin).json()["venue_id"] == 0
    later = client.get(f"/events/occurrences/{after['series_id']}/2029-02-18", headers=admin).json()
    assert later["venue_mode"] == "rotating" and later["venue_id"] is None

    duplicate = client.post(f"/events/occurrences/{after['series_id']}/{SECOND}/duplicate", headers=admin,
                            json={"date": "2029-02-19"})
    assert duplicate.status_code == 201, duplicate.text
    assert duplicate.json()["venue_mode"] == "fixed"
    assert duplicate.json()["venue_id"] == venue_id
    assert not duplicate.json()["is_recurring"] and not duplicate.json()["possible_venues"]


def test_dated_host_departure_and_return(portal):
    client, _, admin, _, person, (kind, group, _) = setup(portal)
    host = client.post("/venues", params={"group_id": group}, headers=admin, json={
        "name": "Host", "address_source": "person", "person_id": person,
    }).json()["id"]
    key = client.post("/events", headers=admin, json={
        "title": "Study", "event_type_id": kind, "group_id": group,
        "start_date": FIRST, "recurrence": {"frequency": "weekly"}, "venue_mode": "rotating",
    }).json()["id"]
    paths = [f"/events/occurrences/{key}/{day}" for day in (FIRST, SECOND, "2029-02-18")]
    for path, venue in zip(paths, [host, host, 0]):
        assert client.patch(path, headers=admin, json={"venue_id": venue}).status_code == 200
    url = f"/events/series/{key}"
    rule = {"effective_date": SECOND, "venue_id": host, "included": False}
    result = client.request("PUT", url, headers=admin, json={"rotation_changes": [rule]})
    assert result.status_code == 200, result.text
    assert result.json()["rotation_changes"] == [rule]
    dates = [client.get(path, headers=admin).json() for path in paths]
    assert [d["venue_id"] for d in dates] == [host, None, 0]
    assert [v["id"] for v in dates[1]["possible_venues"]] == [0]
    assert client.patch(paths[1], headers=admin, json={"venue_id": host}).status_code == 400
    assert client.request("PUT", url, headers=admin, json={"rotation_changes": [
        dict(rule, included=True, effective_date="2029-02-18")]}).status_code == 200
    assert len(client.get(paths[2], headers=admin).json()["possible_venues"]) == 2
    assert len(client.get(paths[1], headers=admin).json()["possible_venues"]) == 1


def test_initial_rotation_on_create_and_conversion(portal):
    client, _, admin, _, person, (kind, group, _) = setup(portal)
    host = client.post("/venues", params={"group_id": group}, headers=admin, json={
        "name": "Host", "address_source": "person", "person_id": person,
    }).json()["id"]
    base = {"title": "Study", "event_type_id": kind, "group_id": group,
            "start_date": FIRST, "recurrence": {"frequency": "weekly"}}
    rotation = {"venue_mode": "rotating", "venue_id": None, "excluded_venue_ids": [0]}
    for exclusions in ([0, host], [999999]):
        invalid = dict(base, **rotation)
        invalid["excluded_venue_ids"] = exclusions
        assert client.post("/events", headers=admin, json=invalid).status_code == 400
    for convert in (False, True):
        request = dict(base, **({"venue_id": 0} if convert else rotation))
        result = client.post("/events", headers=admin, json=request)
        assert result.status_code == 201, result.text
        key = result.json()["id"]
        if convert:
            assert client.request("PUT", f"/events/series/{key}", headers=admin, json=rotation).status_code == 200
        date = client.get(f"/events/occurrences/{key}/{FIRST}", headers=admin).json()
        assert [v["id"] for v in date["possible_venues"]] == [host]
        assert date["venue_id"] is None
