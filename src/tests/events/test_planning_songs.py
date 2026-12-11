import asyncio
import json as codec
from types import SimpleNamespace
from urllib.parse import urlencode
from datetime import date, datetime

import pytest
from fastapi import FastAPI, HTTPException, Response

from src.app.access.service import scopes_for
from src.app.events.models.events import PlanInput
from src.app.events.routers.planning_songs import planning_editor_context, router
from src.app.events.services.eventService import EventService
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.media.models.database.models import MediaItem
from src.app.users.routers.login import get_current_user
from src.app.worship.daos.songDAO import SongDAO
from src.app.worship.models.database.models import Sheet, Song

from test_events_services import _sunday_service, db, events  # pytest fixtures
from test_rbac_planning import actor_factory  # pytest fixture


@pytest.fixture
def library(db):
    song = Song(id=199, name="Amazing Grace", code="A", secondary_name="Grace", song_key="D",
                style="Private internal style", ccli_number="99999", video_link="Private media link",
                tags=["Hymn"], themes=["Grace"], scripture_references=["Ephesians 2:8"])
    media = MediaItem(created=datetime(2026, 11, 1), store="test", address="Private path", filename="Private PDF")
    db.add_all([song, media])
    db.flush()
    db.add_all([
        Sheet(id=11, song_id=song.id, type="GUITAR", sheet_key="D", media_item_id=media.id),
        Sheet(id=12, song_id=song.id, type="LEAD", sheet_key="D", media_item_id=None),
    ])
    db.commit()
    return song.id


class ASGITest:
    def __init__(self, app):
        self.app = app

    def get(self, endpoint, **kwargs):
        return self.request("GET", endpoint, **kwargs)

    def post(self, endpoint, **kwargs):
        return self.request("POST", endpoint, **kwargs)

    def request(self, method, endpoint, *, params=None, json=None):
        body = codec.dumps(json).encode() if json is not None else b""
        messages = []
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.disconnect"}
            sent = True
            return {"type": "http.request", "body": body}

        async def send(message):
            messages.append(message)

        asyncio.run(self.app({
            "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
            "scheme": "http", "path": endpoint, "root_path": "",
            "query_string": urlencode(params or {}, doseq=True).encode(),
            "headers": [(b"content-type", b"application/json")] if json is not None else [],
            "method": method, "server": ("localhost", 80), "client": ("localhost", 0),
        }, receive, send))
        raw = b"".join(message.get("body", b"") for message in messages)
        headers = {key.decode(): value.decode() for key, value in messages[0]["headers"]}
        return SimpleNamespace(status_code=messages[0]["status"], text=raw.decode(), headers=headers,
                               json=lambda: codec.loads(raw))


def app_for(db, events, actor=None):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[EventService] = lambda: events
    app.dependency_overrides[SongDAO] = lambda: SongDAO(db)
    if actor:
        app.dependency_overrides[get_current_user] = lambda: actor
    return ASGITest(app)


def path(series, day):
    return f"/events/occurrences/{series.id}/{day.isoformat()}/planning"


def test_planner_can_search_and_suggest_without_song_library_permission(db, events, actor_factory, library):
    series = _sunday_service(events, db)
    day = date(2026, 11, 1)
    # A custom planner role still gets the planning picker with no library grant.
    from src.app.access.models import PersonRole, Role, RoleGrant

    leader = actor_factory("no-role")
    role = Role(key="planner-only", name="Planner only", name_key="planner only", grants=[
        RoleGrant(permission="services.view", scope="global"),
        RoleGrant(permission="services.edit", scope="global"),
    ])
    db.add(role)
    db.flush()
    db.add(PersonRole(person_id=leader.person_id, role_id=role.id))
    db.commit()
    client = app_for(db, events, leader)
    endpoint = path(series, day)

    assert not scopes_for(db, leader.person_id, "songs.view")
    response = client.get(f"{endpoint}/songs", params={"search": "grace"})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "private, no-store"
    assert response.json()["items"] == [{
        "id": library, "name": "Amazing Grace", "secondary_name": "Grace", "code": "A", "song_key": "D",
        "themes": ["Grace"], "tags": ["Hymn"], "scripture_references": ["Ephesians 2:8"],
    }]
    suggest = client.post(f"{endpoint}/song-suggestions", json={"theme": "Grace"})
    assert suggest.status_code == 200
    assert suggest.json()[0]["matched_themes"] == ["Grace"]
    assert all(key not in suggest.json()[0] for key in ("lyrics", "sheets", "ccli_number", "authors"))
    charts = client.get(f"{endpoint}/song-charts/{library}")
    assert charts.status_code == 200
    assert charts.json() == {"song_key": "D", "sheets": [{"type": "GUITAR", "sheet_key": "D"}]}
    assert client.get(f"{endpoint}/song-charts/{library + 1}").status_code == 404
    assert client.get(f"{endpoint}/songs", params={"search": "grace", "page_size": 100}).status_code == 422


def test_planning_endpoint_denies_readers_unauthenticated_and_cancelled(db, events, actor_factory):
    series = _sunday_service(events, db)
    day = date(2026, 11, 1)
    member = actor_factory("team-member")
    events.save_plan(series.id, day, PlanInput(items=[{"item_type": "reading", "person_id": member.person_id}]))
    prefix = path(series, day)
    assert app_for(db, events).get(f"{prefix}/songs", params={"search": "grace"}).status_code == 401
    assert app_for(db, events, member).get(f"{prefix}/songs", params={"search": "grace"}).status_code == 403
    leader = actor_factory("service-leader")
    events.cancel_occurrence(series.id, day)
    with pytest.raises(HTTPException) as error:
        planning_editor_context(series.id, day, Response(), events, leader)
    assert error.value.status_code == 409
    assert app_for(db, events, leader).get(f"{path(series, date(2026, 11, 2))}/songs").status_code == 404


def test_history_uses_service_date_and_filters_to_visible_occurrences(db, events, actor_factory, library):
    series = _sunday_service(events, db)
    leader = actor_factory("service-leader")
    coordinator = actor_factory("worship-coordinator")
    band = Group(name="Band", status="active")
    db.add(band)
    db.flush()
    db.add(GroupMembership(group_id=band.id, person_id=coordinator.person_id, status="active"))
    db.commit()
    item = {"item_type": "song", "song_id": library}
    for day in (1, 8, 15, 29):
        events.save_plan(series.id, date(2026, 11, day), PlanInput(
            status="final", worship_team_group_id=band.id if day in (1, 15) else None,
            items=[item, item],
        ))
    events.cancel_occurrence(series.id, date(2026, 11, 15))
    target = date(2026, 11, 22)
    events.save_plan(series.id, target, PlanInput(worship_team_group_id=band.id, items=[item]))
    endpoint = f"{path(series, target)}/song-usage"
    result = app_for(db, events, leader).get(endpoint, params={"song_ids": library})
    assert result.status_code == 200
    assert result.json() == [{"song_id": library, "last_used": "2026-11-08", "times_used_last_3_months": 2}]
    scoped = app_for(db, events, coordinator).get(endpoint, params={"song_ids": library})
    assert scoped.status_code == 200
    assert scoped.json() == [{"song_id": library, "last_used": "2026-11-01", "times_used_last_3_months": 1}]
