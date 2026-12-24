from datetime import datetime

from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import enforce_access
from src.app.departments.models.database.models import Department
from src.app.departments.routers import department
from src.app.groups import member_maps
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.people.models.database.models import Address, PeopleAddress, Person, Household
from src.app.seed import ReferenceSeed
from src.tests.users.test_account_lifecycle import portal, sign_in


def test_maps_and_navigation_respect_scope_opt_out_and_unpin(portal):
    client, engine, (_, target, viewer, outside), _ = portal
    for router in (member_maps.router, department.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        ministry = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        tuesday, thursday = [Group(name=name, department_id=ministry.id) for name in ("Tuesday", "Thursday")]
        leader = db.scalar(select(GroupRole).where(GroupRole.designation == "main-leader"))
        db.add_all([tuesday, thursday])
        db.flush()
        for group, pid in [(tuesday, viewer), (tuesday, target), (thursday, target), (thursday, outside)]:
            db.add(GroupMembership(group_id=group.id, person_id=pid, role_id=leader.id if pid == viewer else None))
        address = Address(type="home", street="Private Street", city="Midrand", country="ZA",
                          latitude=-25.963718, longitude=28.102371)
        db.add(PeopleAddress(person_id=target, address=address))
        for person in [Person(first_name="Ungrouped", last_name="Example"),
                       Person(first_name="Archived", last_name="Example", archived_at=datetime.now())]:
            db.add(PeopleAddress(person=person, address=address))
        # An opted-out person's household can still contain other visible members.
        db.add(Household(name="Example household", leader_id=target, address=address, people=[db.get(Person, outside)]))
        db.commit()
        mid, gid, other = ministry.id, tuesday.id, thursday.id
    admin, _ = sign_in(client, "admin@example.com")
    scoped, _ = sign_in(client, "maya@example.com")
    group_path = f"/member-maps/groups/{gid}"
    whole = f"/member-maps/ministries/{mid}"
    directory = "/member-maps/people"
    assert client.get(directory).status_code == 401
    assert client.get(directory, headers=scoped).status_code == 403
    assert client.get(group_path).status_code == 401
    assert client.get(whole, headers=scoped).status_code == 403
    assert client.get(f"/member-maps/groups/{other}", headers=scoped).status_code == 403
    options = client.get("/member-maps", headers=scoped).json()
    assert options == {"groups":[{"id":gid,"name":"Tuesday"}], "ministries":[]}
    pins = client.get("/navigation/pinned-ministries", headers=scoped).json()
    assert len(pins) == 1 and not pins[0]["overview"] and pins[0]["groups"] == options["groups"]
    assert client.get("/navigation/pinned-ministries", headers=admin).json()[0]["overview"]
    response = client.get(group_path, headers=scoped)
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["areas"] == [{"south":-25.97,"west":28.1,"precision":"area","members":["Lydia Example"]}]
    assert all(value not in response.text for value in ("Private Street", "25.963718", "28.102371", "Noah"))
    assert client.get(whole, headers=admin).json()["areas"][0]["members"] == ["Lydia Example","Noah Example"]
    pref = f"/people/{target}/map-preference"
    assert client.request("PUT", pref, headers=scoped, json={"excluded":True}).status_code == 403
    assert client.request("PUT", pref, headers=admin, json={"excluded":True}).status_code == 200
    people_map = client.get(directory, headers=admin)
    assert people_map.headers["cache-control"] == "private, no-store"
    assert people_map.json()["areas"] == [{"south": -25.97, "west": 28.1, "precision": "area",
                                          "members": ["Noah Example", "Ungrouped Example"]}]
    hidden = client.get(group_path, headers=scoped).json()
    assert {key: hidden[key] for key in ("name", "precision", "unplaced", "areas", "people")} == {
        "name": "Tuesday", "precision": "area", "unplaced": 1, "areas": [], "people": []}
    assert [row["name"] for row in hidden["unplaced_people"]] == ["Maya Example"]
    assert client.get(whole, headers=admin).json()["areas"][0]["members"] == ["Noah Example"]
    assert client.request("PUT", f"/departments/{mid}", headers=admin, json={"show_in_main_menu":False}).status_code == 200
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        db.query(GroupMembership).filter_by(person_id=viewer).update({"status":"inactive"})
        db.commit()
    assert not client.get("/navigation/pinned-ministries", headers=admin).json()
    # New navigation requests all accessible ministries, independent of the legacy pin flag.
    all_admin = client.get("/navigation/pinned-ministries", params={"include_all": True}, headers=admin).json()
    assert any(row["id"] == mid for row in all_admin)
    all_scoped = client.get("/navigation/pinned-ministries", params={"include_all": True}, headers=scoped).json()
    assert not any(row["id"] == mid for row in all_scoped)

    assert client.get(group_path, headers=scoped).status_code == 403
    assert client.get("/member-maps", headers=scoped).status_code == 403
    with Session(engine) as db:
        role = Role(key="maps-only", name="Map reviewer",name_key="map reviewer",
                    grants=[RoleGrant(permission="addresses.view",scope="global")])
        db.add(role)
        db.flush()
        db.add(PersonRole(person_id=viewer, role_id=role.id))
        db.commit()
    assert client.get(directory, headers=scoped).status_code == 200
    assert client.get(whole, headers=scoped).status_code == 200
    assert client.get(f"/departments/{mid}", headers=scoped).status_code == 403


def test_city_fallback_sends_only_locality_and_reuses_results(monkeypatch):
    calls = []
    class Result:
        def raise_for_status(self): pass
        def json(self):
            return {"results":[{"result_type":"city","lat":-25.98765,"lon":28.12345}]}
    def lookup(url, *, params, timeout):
        calls.append(params)
        return Result()
    monkeypatch.setattr(member_maps.requests, "get", lookup)
    member_maps.city_cell.cache_clear()
    try:
        assert member_maps.city_cell("midrand","za") == (-2599,2812)
        assert member_maps.city_cell("midrand","za") == (-2599,2812)
        assert len(calls) == 1 and calls[0]["type"] == "city" and calls[0]["city"] == "midrand"
    finally:
        member_maps.city_cell.cache_clear()


def test_pin_filters_multi_group_choices_and_worship_link(portal):
    client, engine, (_, _, viewer, _), _ = portal
    for router in (member_maps.router, department.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        study = db.scalar(select(Department).where(Department.ministry_key == "bible-study"))
        from src.app.events.models.database.models import MinistryRosterSettings
        worship = Department(name="Music teams", ministry_key="worship", show_in_main_menu=True, address_map_enabled=True)
        db.add(worship)
        db.flush()
        choir = Group(name="Choir", department_id=worship.id)
        db.add(choir)
        db.flush()
        db.add(MinistryRosterSettings(purpose="worship", group_id=choir.id))
        role = db.scalar(select(GroupRole.id).where(GroupRole.designation == "main-leader"))
        for name in ("Tuesday", "Thursday", "Friday"):
            group = Group(name=name, department_id=study.id)
            db.add(group)
            db.flush()
            if name != "Friday":
                db.add(GroupMembership(group_id=group.id, person_id=viewer, role_id=role))
        edit = Role(key="edit-ministries", name="Edit ministries", name_key="edit ministries",
                    grants=[RoleGrant(permission="departments.edit", scope="global")])
        db.add(edit)
        db.flush()
        db.add(PersonRole(person_id=viewer, role_id=edit.id))
        db.commit()
        mid, worship_id = study.id, worship.id
    viewer_auth, _ = sign_in(client, "maya@example.com")
    pins = client.get("/navigation/pinned-ministries", headers=viewer_auth).json()
    assert len(pins) == 1
    assert pins[0]["has_study_maps"] and not pins[0]["ministry_map"]
    study_choices = client.get("/member-maps", params={"department_id": mid}, headers=viewer_auth).json()
    assert study_choices == {"ministries": [], "groups": pins[0]["groups"]}
    assert client.get("/member-maps", params={"department_id": worship_id}, headers=viewer_auth).json() == {"ministries": [], "groups": []}
    assert [g["name"] for g in pins[0]["groups"]] == ["Thursday", "Tuesday"]
    assert client.request("PUT", f"/departments/{mid}", headers=viewer_auth, json={"show_in_main_menu": False}).status_code == 403
    admin_auth, _ = sign_in(client, "admin@example.com")
    worship_choices = client.get("/member-maps", params={"department_id": worship_id}, headers=admin_auth).json()
    assert [row["name"] for row in worship_choices["groups"]] == ["Choir"]
    assert [row["id"] for row in worship_choices["ministries"]] == [worship_id]
    admin_pins = client.get("/navigation/pinned-ministries", headers=admin_auth).json()
    assert [pin["name"] for pin in admin_pins if pin["worship"]] == ["Music teams"]


def test_ministry_identity_and_settings_are_independent_of_name(portal):
    from src.app.rosters import router as rosters

    client, _, (_, _, _, _), _ = portal
    for router in (member_maps.router, department.router, rosters.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(client, "admin@example.com")
    scoped, _ = sign_in(client, "maya@example.com")
    payload = dict(name="Sunday Readers", ministry_type="corporate-bible-reading", roster_enabled=True)
    new = client.request("POST", "/departments", headers=admin, json=payload)
    assert new.status_code == 201, new.text
    first = new.json()
    mid = first["id"]
    assert first["roster_enabled"] and first["events_enabled"] and not first["address_map_enabled"] and not first["show_in_main_menu"]
    assert client.request("POST", "/departments", headers=admin,
                          json={**payload, "name": "Second reading team"}).status_code == 409
    choices = client.get("/departments/types", headers=admin).json()
    assert next(row for row in choices if row["key"] == payload["ministry_type"])["in_use"]
    assert client.get(f"/member-maps/ministries/{mid}", headers=admin).status_code == 404
    settings = dict(name="Reading on Sundays", address_map_enabled=True, show_in_main_menu=True)
    assert client.request("PUT", f"/departments/{mid}", headers=scoped, json=settings).status_code == 403
    changed = client.request("PUT", f"/departments/{mid}", headers=admin, json=settings)
    assert changed.status_code == 200, changed.text
    assert changed.json()["ministry_type"] == payload["ministry_type"]
    pins = client.get("/navigation/pinned-ministries", headers=admin).json()
    assert any(row["id"] == mid and row["roster"] and row["events"] and row["ministry_map"] for row in pins)
    assert client.get(f"/member-maps/ministries/{mid}", headers=admin).status_code == 200
    assert client.get(f"/member-maps/ministries/{mid}", headers=scoped).status_code == 403
    assert client.get("/ministry-rosters", headers=admin).json() == [
        {"id": mid, "name": settings["name"], "ministry_type": payload["ministry_type"]}
    ]
    custom = dict(name="Welcome ministry", ministry_type="custom", custom_type_label="Welcome  Team", roster_enabled=True)
    created = client.request("POST", "/departments", headers=admin, json=custom)
    assert created.status_code == 201, created.text
    assert client.request("POST", "/departments", headers=admin,
                          json={**custom, "name": "Another welcome ministry", "custom_type_label": " welcome team "}).status_code == 409
    saved = client.request("PUT", f"/departments/{mid}", headers=admin, json={"roster_enabled": False, "address_map_enabled": False, "events_enabled": False})
    assert saved.status_code == 200 and saved.json()["events_enabled"] is False
    assert client.get(f"/member-maps/ministries/{mid}", headers=admin).status_code == 404
    assert client.get(f"/ministry-rosters/{mid}", headers=admin,
                      params={"start": "2026-12-13", "end": "2026-12-20"}).status_code == 404
    pins = client.get("/navigation/pinned-ministries", headers=admin).json()
    assert any(row["id"] == mid and not row["roster"] and not row["events"] and not row["ministry_map"] for row in pins)


def test_ministry_icon_is_an_optional_validated_setting_used_by_pins(portal):
    client, _, _, _ = portal
    for router in (member_maps.router, department.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(client, "admin@example.com")
    payload = dict(name="Bible Study", ministry_type="bible-study", icon="book-open", show_in_main_menu=True)
    created = client.request("POST", "/departments", headers=admin, json=payload)
    assert created.status_code == 201, created.text
    mid = created.json()["id"]
    assert created.json()["icon"] == "book-open"
    assert [m["icon"] for m in client.get("/navigation/pinned-ministries", headers=admin).json()] == ["book-open"]
    renamed = client.request("PUT", f"/departments/{mid}", headers=admin, json={"name": "Study groups"})
    assert renamed.json()["icon"] == "book-open"
    assert client.request("PUT", f"/departments/{mid}", headers=admin, json={"icon": "<svg>"}).status_code == 422
    cleared = client.request("PUT", f"/departments/{mid}", headers=admin, json={"icon": None})
    assert cleared.status_code == 200 and cleared.json()["icon"] is None
    pins = client.get("/navigation/pinned-ministries", headers=admin).json()
    assert [(m["icon"], m["ministry_type"]) for m in pins] == [(None, "bible-study")]


def test_worship_sidebar_defaults_on_and_respects_explicit_setting(portal):
    client, engine, (_, _, viewer, outside), _ = portal
    for router in (member_maps.router, department.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        songs = Role(key="songs-only", name="Songs only", name_key="songs only",
                     grants=[RoleGrant(permission="songs.view", scope="global")])
        db.add(songs)
        db.flush()
        db.add(PersonRole(person_id=viewer, role_id=songs.id))
        db.commit()
    admin, _ = sign_in(client, "admin@example.com")
    song_reader, _ = sign_in(client, "maya@example.com")
    def pins(headers):
        return [p for p in client.get("/navigation/pinned-ministries", headers=headers).json() if p["worship"]]
    assert not pins(admin)
    created = client.request("POST", "/departments", headers=admin, json={
        "name": "Music and Worship", "ministry_type": "worship", "icon": "music",
    })
    assert created.status_code == 201, created.text
    assert created.json()["show_in_main_menu"]
    mid = created.json()["id"]
    assert pins(admin)[0]["name"] == "Music and Worship"
    browse = pins(song_reader)[0]
    assert browse["id"] == mid and browse["icon"] == "music"
    assert not browse["overview"] and not browse["groups"] and not browse["roster"] and not browse["ministry_map"]
    off = client.request("PUT", f"/departments/{mid}", headers=admin, json={"show_in_main_menu": False})
    assert off.status_code == 200 and not off.json()["show_in_main_menu"]
    assert not pins(admin) and not pins(song_reader)
    renamed = client.request("PUT", f"/departments/{mid}", headers=admin, json={"name": "Music Team"})
    assert not renamed.json()["show_in_main_menu"] and not pins(song_reader)
    assert client.request("PUT", f"/departments/{mid}", headers=admin, json={"show_in_main_menu": True}).status_code == 200
    assert pins(song_reader)[0]["name"] == "Music Team"
    assert client.request("PUT", f"/departments/{mid}", headers=admin, json={"active": False}).status_code == 200
    assert not pins(admin)


def test_new_ministry_coordinator_and_member_have_distinct_live_access(portal):
    from src.app.rosters import router as rosters
    from src.app.groups.routers import group
    from src.app.access.service import scopes_for
    client, engine, (_, target, viewer, outside), _ = portal
    for router in (member_maps.router, department.router, rosters.router, group.router):
        client.app.include_router(router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        ReferenceSeed(db).seed()
    admin, _ = sign_in(client, "admin@example.com")
    viewer_auth, _ = sign_in(client, "maya@example.com")
    results = []
    for key, name, leader in [("service-leading", "Service leaders", viewer), ("hospitality", "Hospitality", target)]:
        create = client.post("/departments", headers=admin, json={
            "name": name, "ministry_type": key, "apply_role_defaults": True, "group_names": [name],
            "leader_person_id": leader, "roster_enabled": True})
        assert create.status_code == 201, create.text
        results.append(create.json())
    first, second = results
    assert first["show_in_main_menu"] and first["access_configured"]
    assert [p["id"] for p in client.get("/ministry-rosters", headers=viewer_auth).json()] == [first["id"]]
    first_url = f"/groups/{first['groups'][0]['id']}/members"
    second_url = f"/groups/{second['groups'][0]['id']}/members"
    assert client.get(second_url, headers=viewer_auth).status_code == 403
    assert client.post(first_url, headers=viewer_auth, json={"person_id": outside}).status_code == 403
    path = f"/access/membership-requests/{first['groups'][0]['id']}"
    assert client.post(f"/access/membership-requests/{second['groups'][0]['id']}/people/{outside}",
                       headers=viewer_auth).status_code == 403
    result = client.post(f"{path}/people/{outside}", headers=viewer_auth)
    assert result.status_code == 200, result.text
    with Session(engine) as db:
        assert not scopes_for(db, outside, "services.edit")
    decision = f"{path}/{result.json()['requests'][0]['id']}/decision"
    body = {"approve": True, "roles": result.json()["roles"]}
    assert client.post(decision, headers=viewer_auth, json=body).status_code == 403
    assert client.post(decision, headers=admin, json=body).status_code == 200
    assert client.post(decision, headers=admin, json=body).status_code == 409
    with Session(engine) as db:
        assert scopes_for(db, outside, "services.edit") == {"global"}
        assert not scopes_for(db, viewer, "services.edit")
    assert client.request("DELETE", first_url + f"/{outside}", headers=admin).status_code == 200
    with Session(engine) as db:
        assert not scopes_for(db, outside, "services.edit")
