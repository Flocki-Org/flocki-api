from datetime import datetime, timedelta, date, time
from fastapi import Depends
from sqlalchemy.orm import Session

from src.app.access.policy import enforce_access
from src.app.church.models.database.models import Church
from src.app.events.models.database.models import EventSeries, EventOccurrence, EventType
from src.app.sermons.models import Sermon
from src.app.website.router import public_router, router
from src.app.website.service import website_url
from src.tests.users.test_account_lifecycle import portal, sign_in


def setup_site(portal):
    client, engine, *_ = portal
    client.app.include_router(router, dependencies=[Depends(enforce_access)])
    client.app.include_router(public_router, dependencies=[Depends(enforce_access)])
    with Session(engine) as db:
        db.add(Church(name="Grace", created=datetime.now()))
        db.commit()
    auth, _ = sign_in(client, "admin@example.com")
    data = client.get("/website", headers=auth).json()
    return client, auth, dict(data["draft"], mode="hosted")


def test_publication(portal):
    c, auth, draft = setup_site(portal)
    assert c.get("/website").status_code == 401
    other, _ = sign_in(c, "maya@example.com")
    assert c.post("/website/publish", headers=other, params={"revision": 0}).status_code == 403
    draft["pages"][3]["body"] = "Hidden page"

    def save(rev):
        return c.request("PUT", "/website", params={"revision": rev}, json=draft, headers=auth)

    draft["logo"] = 42
    assert save(0).status_code == 422
    draft["logo"] = None
    draft["external"] = "javascript:alert(1)"
    assert save(0).status_code == 422
    draft["external"] = None
    assert save(0).status_code == 200
    assert c.get("/website-api/website").status_code == 404
    assert save(0).status_code == 409
    assert c.post("/website/publish", headers=auth, params={"revision": 1}).status_code == 200
    draft["name"] = "Second draft"
    assert save(2).status_code == 200
    live = c.get("/website-api/website")
    assert live.json()["site"]["name"] == "Grace"
    assert live.json()["is_demo"] is False
    # The publication endpoint carries the authoritative demo marker without a separate bootstrap.
    from dataclasses import replace
    from src.app.tenancy.context import require_tenant, tenant_context
    with tenant_context(replace(require_tenant(), is_demo=True)):
        assert c.get("/website-api/website").json()["is_demo"] is True
    assert "Hidden page" not in live.text
    with Session(portal[1]) as db:
        assert website_url(db, "https://example.org") == "https://example.org/web"
    draft.update(mode="external", external="https://example.com")
    assert save(3).status_code == 200
    assert c.post("/website/publish", headers=auth, params={"revision": 4}).status_code == 200
    assert c.get("/website-api/website").status_code == 404
    with Session(portal[1]) as db:
        assert website_url(db) == "https://example.com/"
    assert c.post("/website/unpublish", headers=auth, params={"revision": 5}).status_code == 200
    with Session(portal[1]) as db:
        assert website_url(db) is None
    assert c.get("/website/history/1", headers=auth).json()["name"] == "Grace"


def test_website_layout_and_menu_choices_are_published_separately_from_page_visibility(portal):
    c, auth, draft = setup_site(portal)
    draft.update(theme="Grace", layout="pages", hero_style="panoramic")
    draft["pages"][1].update(show_in_menu=False, heading="Plan a visit")
    draft["pages"][3].update(show_in_menu=True, heading="Private beliefs draft")
    assert c.request("PUT", "/website", headers=auth, params={"revision": 0}, json=draft).status_code == 200
    assert c.get("/website-api/website").status_code == 404
    saved = c.get("/website", headers=auth).json()["draft"]
    assert (saved["theme"], saved["layout"], saved["hero_style"]) == ("Grace", "pages", "panoramic")
    assert saved["pages"][1]["show_in_menu"] is False

    assert c.post("/website/publish", headers=auth, params={"revision": 1}).status_code == 200
    draft.update(layout="single", hero_style="theme")
    draft["pages"][1]["show_in_menu"] = True
    assert c.request("PUT", "/website", headers=auth, params={"revision": 2}, json=draft).status_code == 200

    public = c.get("/website-api/website").json()["site"]
    assert (public["theme"], public["layout"], public["hero_style"]) == ("Grace", "pages", "panoramic")
    pages = {page["slug"]: page for page in public["pages"]}
    assert pages["visit"]["show_in_menu"] is False
    assert pages["visit"]["heading"] == "Plan a visit"
    assert "beliefs" not in pages


def test_invalid_website_layout_hero_and_menu_choices_do_not_save(portal):
    c, auth, draft = setup_site(portal)
    for field, invalid in (("layout", "split"), ("hero_style", "tiled")):
        payload = {**draft, field: invalid}
        assert c.request("PUT", "/website", headers=auth, params={"revision": 0}, json=payload).status_code == 422
    draft["pages"][1]["show_in_menu"] = "false"
    assert c.request("PUT", "/website", headers=auth, params={"revision": 0}, json=draft).status_code == 422
    assert c.get("/website", headers=auth).json()["revision"] == 0


def test_legacy_website_snapshot_loads_without_new_presentation_fields(portal):
    from src.app.website.models import Publication, Website

    c, auth, draft = setup_site(portal)
    draft.pop("layout")
    draft.pop("hero_style")
    for page in draft["pages"]:
        page.pop("show_in_menu")

    with Session(portal[1]) as db:
        db.add(Publication(id=1, content=draft, created=datetime.now()))
        db.flush()
        db.add(Website(id=1, revision=2, draft=draft, live=1))
        db.commit()

    legacy = c.get("/website/history/1", headers=auth).json()
    assert "layout" not in legacy and "hero_style" not in legacy
    public = c.get("/website-api/website").json()["site"]
    assert public["layout"] is None and public["hero_style"] is None
    assert all("show_in_menu" not in page for page in public["pages"])

    assert c.request("PUT", "/website", headers=auth, params={"revision": 2}, json=legacy).status_code == 200
    assert c.post("/website/publish", headers=auth, params={"revision": 3}).status_code == 200
    public = c.get("/website-api/website").json()["site"]
    assert public["layout"] is None and public["hero_style"] is None
    assert all(page["show_in_menu"] is None for page in public["pages"])


def test_public_calendar_and_sermons(portal):
    c, auth, draft = setup_site(portal)
    day = date.today() + timedelta(days=3)
    with Session(portal[1]) as db:
        db.add(
            EventSeries(
                id=1,
                event_type=EventType(name="Service", has_order_of_service=True),
                title="Secret",
                description="Secret",
                start_date=day,
                start_time=time(9),
                frequency="weekly",
                by_weekday=day.strftime("%a")[:2].upper(),
                until=day + timedelta(days=7),
            )
        )
        db.add(EventOccurrence(series_id=1, original_date=day, status="cancelled"))
        db.add(
            EventOccurrence(
                series_id=1, original_date=day + timedelta(days=7), moved_to_date=day + timedelta(days=8)
            )
        )
        db.add(Sermon(id=1, title="Hope", share_ready=1, service_notes="Secret", manuscript="Secret"))
        db.add(Sermon(id=2, title="Secret", share_ready=1))
        db.commit()
    editor = c.get("/website", headers=auth)
    assert editor.status_code == 200
    assert editor.json()["schedule"][0]["day"] == str(day + timedelta(days=8))
    draft["listings"] = [dict(kind="services", source=1, title="Sunday")]
    draft["messages"] = [dict(source=1, title="Hope")]
    draft["pages"][7]["enabled"] = True
    assert c.request("PUT", "/website", headers=auth, params={"revision": 0}, json=draft).status_code == 200
    assert c.post("/website/publish", headers=auth, params={"revision": 1}).status_code == 200
    assert "Secret" not in c.get("/website-api/website").text
    assert c.get("/website-api/events").json() == []
    (service,) = c.get("/website-api/services").json()
    assert service["day"] == str(day + timedelta(days=8))
    assert len(c.get("/website-api/sermons").json()) == 1
    with Session(portal[1]) as db:
        db.get(Sermon, 1).share_ready = 0
        db.commit()
    assert c.get("/website-api/sermons").json() == []


def test_public_app_only_serves_read_only_website_routes():
    from src.app.website.public import app

    routes = app.openapi()["paths"]
    assert "/website-api/website" in routes
    assert all(path.startswith("/website-api/") and set(route) == {"get"} for path, route in routes.items())


def test_media_visibility(portal):
    from fastapi import Response
    from src.app.website.models import WebsiteImage
    from src.app.media.services.mediaService import MediaService
    from types import SimpleNamespace

    client, headers, draft = setup_site(portal)
    with Session(portal[1]) as db:
        db.add(WebsiteImage(id=10, name="public"))
        db.add(WebsiteImage(id=11, name="hidden"))
        db.commit()
    client.app.dependency_overrides[MediaService] = lambda: SimpleNamespace(
        get_media_item_by_id=lambda *a, **kw: Response("image")
    )
    path = "/website-api/website/images/"
    draft["logo"] = 10
    draft["pages"][3]["image"] = 11
    assert (
        client.request("PUT", "/website", headers=headers, params={"revision": 0}, json=draft).status_code
        == 200
    )
    assert client.get(path + "10").status_code == 404
    assert client.post("/website/publish", headers=headers, params={"revision": 1}).status_code == 200
    assert client.get(path + "10").text == "image"
    assert client.get(path + "11").status_code == 404
    assert client.post("/website/unpublish", headers=headers, params={"revision": 2}).status_code == 200
    assert client.get(path + "10").status_code == 404


def test_logo_only_installed_for_original_demo_church(portal, monkeypatch):
    from src.app.church import demo_logo
    from src.app.config import settings
    from unittest.mock import Mock

    client, headers, _ = setup_site(portal)
    monkeypatch.setattr(settings, "flocki_media_store", "s3")
    storage = Mock()
    monkeypatch.setattr(demo_logo, "S3Utils", storage)
    with Session(portal[1]) as db:
        church = db.get(Church, 1)
        church.name = "CityChurch"
        db.flush()
        demo_logo.install_demo_logo(db)
        storage.assert_not_called()
        church.created = demo_logo.DEMO_CREATED
        db.flush()
        demo_logo.install_demo_logo(db)
        db.commit()
        logo_id = church.logo_image_id
        assert logo_id
        demo_logo.install_demo_logo(db)
        storage.return_value.upload_file.assert_called_once()
    assert client.get("/website", headers=headers).json()["draft"]["logo"] == logo_id


def test_automatic_events(portal):
    client, headers, draft = setup_site(portal)
    assert draft["event_window_months"] == 1
    day = date.today() + timedelta(days=5)
    with Session(portal[1]) as db:
        kind = EventType(name="Outreach")
        for index in range(35):
            db.add(EventSeries(event_type=kind, title=f"Event {index}", start_date=day,
                               website_public=True, description="Private", website_details="Welcome"))
        db.add(EventSeries(event_type=kind, title="Private", start_date=day))
        db.add(EventSeries(event_type=kind, title="Later", start_date=day + timedelta(days=40),
                           website_public=True))
        db.add(EventSeries(event_type=kind, title="Conference", start_date=day + timedelta(days=500),
                           website_public=True, website_immediate=True))
        db.commit()
    preview = client.get("/website", headers=headers).json()["public_events"]
    assert [item["minimum_months"] for item in preview[-2:]] == [2, 0]
    for revision, months in [(0, 1), (2, 2)]:
        draft["event_window_months"] = months
        assert client.request("PUT", "/website", headers=headers, params={"revision": revision}, json=draft).status_code == 200
        assert client.post("/website/publish", headers=headers, params={"revision": revision + 1}).status_code == 200
        response = client.get("/website-api/events")
        assert "Private" not in response.text and "minimum_months" not in response.text
        assert len(response.json()) == 35 + months
        assert response.json()[0]["details"] == "Welcome"
        assert response.json()[-1]["title"] == "Conference"
    with Session(portal[1]) as db:
        db.query(EventSeries).update({"website_public": False, "website_immediate": False})
        db.commit()
    assert client.get("/website-api/events").json() == []


def test_nearest_event_after_moves_and_cancellations(portal):
    from src.app.website.service import public_events

    now = datetime(2027, 1, 31, 11)
    today = now.date()
    with Session(portal[1]) as db:
        kind = EventType(name="Meetings")
        def add(title, offset, **kwargs):
            series = EventSeries(event_type=kind, title=title, start_date=today + timedelta(days=offset),
                                 website_public=True, **kwargs)
            db.add(series)
            db.flush()
            return series

        weekly = add("Weekly", 0, frequency="weekly", start_time=time(9))
        add("Last day", 28)
        add("Outside", 29)
        add("Evening", 2, start_time=time(17))
        add("Ended", 0, start_time=time(10))
        add("In progress", 0, start_time=time(10), end_time=time(12))
        add("Archived", 1, archived_at=now)
        for offset, moved in [(7, None), (14, 25), (56, 2)]:
            db.add(EventOccurrence(series_id=weekly.id, original_date=today + timedelta(days=offset),
                                   moved_to_date=today + timedelta(days=moved) if moved else None,
                                   status="scheduled" if moved else "cancelled"))
        db.commit()
        rows = public_events(db, 1, now)
        assert [row["title"] for row in rows] == ["In progress", "Weekly", "Evening", "Last day"]
        assert rows[1]["day"] == "2027-02-02"


def test_old_event_picks_do_not_publish_and_window_is_validated(portal):
    from src.app.website.service import editor_document, public_data

    client, headers, draft = setup_site(portal)
    for months in (0, 13):
        response = client.request("PUT", "/website", headers=headers, params={"revision": 0},
                                  json=dict(draft, event_window_months=months))
        assert response.status_code == 422
    draft.pop("event_window_months")
    draft["listings"] = [dict(kind="events", source=1, title="Old copy", image=42)]
    assert editor_document(draft)["listings"] == []
    assert editor_document(draft)["event_window_months"] == 1
    with Session(portal[1]) as db:
        assert public_data(db, draft)["events"] == []
    assert client.request("PUT", "/website", headers=headers, params={"revision": 0}, json=draft).status_code == 422


def test_visit_hours_publish_only_chosen_recurring_series(portal):
    c, auth, draft = setup_site(portal)
    day = date.today() + timedelta(days=7)
    sunday = day + timedelta(days=(6 - day.weekday()) % 7)
    with Session(portal[1]) as db:
        kind = EventType(name="Service", has_order_of_service=True)
        db.add_all([
            EventSeries(id=1, title="Internal name", description="Internal notes", event_type=kind,
                        start_date=sunday, start_time=time(9), end_time=time(10, 30),
                        frequency="weekly", by_weekday="SU"),
            EventSeries(id=2, title="Unselected", event_type=kind, start_date=sunday, frequency="weekly"),
            EventSeries(id=3, title="Special gathering", event_type=kind, start_date=sunday),
            EventSeries(id=4, title="Ended", event_type=kind, start_date=sunday - timedelta(days=28),
                        frequency="weekly", until=sunday - timedelta(days=21)),
            EventSeries(id=5, title="Public picnic", event_type=EventType(name="Event"),
                        start_date=sunday, website_public=True),
        ])
        db.add(EventOccurrence(series_id=1, original_date=sunday, start_time=time(11), end_time=time(12)))
        db.commit()
    draft["listings"] = [
        dict(kind="services", source=1, title="Sunday worship", details="Everyone welcome."),
        dict(kind="services", source=3, title="Holiday service"),
        dict(kind="services", source=4, title="Old service"),
    ]
    draft["pages"][7]["enabled"] = True
    choices = c.get("/website", headers=auth).json()["regular_services"]
    assert [item["source"] for item in choices] == [1, 2]
    assert choices[0] == dict(source=1, day_label="Weekly on Sunday", start_time="09:00", end_time="10:30")
    assert choices[1]["start_time"] is None and choices[1]["end_time"] is None
    assert c.request("PUT", "/website", headers=auth, params={"revision": 0}, json=draft).status_code == 200
    assert c.post("/website/publish", headers=auth, params={"revision": 1}).status_code == 200
    live = c.get("/website-api/website").json()
    assert live["regular_services"] == [dict(
        day_label="Weekly on Sunday", start_time="09:00", end_time="10:30",
        title="Sunday worship", details="Everyone welcome.", link=None,
    )]
    assert next(item for item in live["services"] if item["title"] == "Sunday worship")["time"] == "11:00"
    assert [item["title"] for item in live["events"]] == ["Public picnic"]
    assert "Internal notes" not in str(live)
    draft["pages"][1]["enabled"] = False
    assert c.request("PUT", "/website", headers=auth, params={"revision": 2}, json=draft).status_code == 200
    assert c.post("/website/publish", headers=auth, params={"revision": 3}).status_code == 200
    live = c.get("/website-api/website").json()
    assert live["regular_services"] == []
    assert live["services"] == []
    assert [item["title"] for item in live["events"]] == ["Public picnic"]
