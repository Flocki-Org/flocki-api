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


def test_public_calendar_and_sermons(portal):
    c, auth, draft = setup_site(portal)
    day = date.today() + timedelta(days=3)
    with Session(portal[1]) as db:
        db.add(
            EventSeries(
                id=1,
                event_type=EventType(name="Service"),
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
