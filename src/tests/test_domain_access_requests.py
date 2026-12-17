import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import rule as access_rule
from src.app.database import Base, get_db
from src.app.domain_events import dispatch
from src.app.domain_events.access_requests import resolve_admin_request, router
from src.app.domain_events.models import AccessRequest, Delivery, DomainEvent
from src.app.model_registry import import_all_models
from src.app.notifications.models import Notice
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor
from src.app.users.models.database.models import User

OWN, SLACK, OTHER, PENDING, CHANNEL = ("test-receipt-" + key for key in ("owned", "slack", "other", "pending", "channel"))
USER, ADMIN, BLIND, NON_ADMIN, DISABLED = ({"x-test-actor": str(i)} for i in range(1, 6))
PATH = "/notifications/activity/"


@pytest.fixture
def client_and_setup(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    visible = {2, 4, 5}
    with Session(engine) as db:
        db.add_all(Person(id=i, first_name=f"Member {i}") for i in range(1, 6))
        db.add_all(User(id=i, person_id=i, email=f"{i}@example.test", enabled=i != 5) for i in range(1, 6))
        db.add_all([Role(id=1, key="superadmin", name="Superadmin", name_key="superadmin"),
                    Role(id=2, key="admin", name="Review Admin", name_key="review admin"),
                    RoleGrant(role_id=2, permission="roles.assign", scope="global")])
        db.add_all([PersonRole(person_id=2, role_id=1), PersonRole(person_id=3, role_id=2),
                    PersonRole(person_id=5, role_id=2)])
        db.add(DomainEvent(id=1, event_type="person.created", entity_id=201))
        db.add_all([
            Delivery(event_id=1, target_kind="person", target_id="1", access_key=OWN, status="sent"),
            Delivery(event_id=1, target_kind="slack_dm", target_id="1", access_key=SLACK, status="sent"),
            Delivery(event_id=1, target_kind="person", target_id="2", access_key=OTHER, status="sent"),
            Delivery(event_id=1, target_kind="person", target_id="3", access_key=PENDING, status="pending"),
            Delivery(event_id=1, target_kind="channel", target_id="1", access_key=CHANNEL, status="sent"),
        ])
        db.commit()

    def session():
        with Session(engine) as db:
            yield db

    def actor(x_test_actor: int | None = Header(None), db=Depends(get_db)):
        user = db.get(User, x_test_actor) if x_test_actor else None
        if user is None:
            raise HTTPException(401)
        return user

    def resolve(db, actor, event):
        return ("Private source title", f"/people/{event.entity_id}") if actor.id in visible else None

    monkeypatch.setattr(dispatch, "resolve_for_recipient", resolve, raising=False)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_sermon_actor] = actor
    with TestClient(app) as client:
        yield client, engine, visible
    engine.dispose()


def test_activity_link_is_bound_to_active_recipient_and_a_sent_private_delivery(client_and_setup):
    client, _, _ = client_and_setup
    assert access_rule("GET", PATH + "{receipt}", router.routes[0].endpoint.__module__) == "independent"
    assert client.get(PATH + OWN).status_code == 401
    cases = [(USER, OTHER), (USER, CHANNEL), (BLIND, PENDING), (ADMIN, OWN),
             (DISABLED, OWN), (USER, "does-not-exist-xxxx"), (USER, "malformed!")]
    for headers, key in cases:
        for method, suffix in ((client.get, ""), (client.post, "/request")):
            response = method(PATH + key + suffix, headers=headers)
            assert response.status_code == 404
            assert response.headers["cache-control"] == "private, no-store"
            assert response.json() == {"detail": "Notification unavailable"}


def test_request_is_idempotent_across_channels_and_only_a_visible_admin_is_notified(client_and_setup):
    client, engine, visible = client_and_setup
    receipt = PATH + OWN
    first = client.get(receipt, headers=USER)
    assert first.json() == {"status": "access_required", "requested": False}
    assert first.headers["cache-control"] == "private, no-store"
    for key in (OWN, OWN, SLACK):
        response = client.post(PATH + key + "/request", headers=USER)
        assert response.json() == {"status": "requested"}
        assert "Private source title" not in response.text and "/people/" not in response.text
    assert client.get(PATH + SLACK, headers=USER).json() == {"status": "access_required", "requested": True}
    with Session(engine) as db:
        request = db.scalars(select(AccessRequest)).one()
        assert request.event_id == 1 and request.requester_id == 1
        notice = db.scalars(select(Notice)).one()
        assert (notice.user_id, notice.target_type, notice.target_id, notice.kind) == (
            2, "domain_access_request", request.id, "domain_access_requested")
        assert resolve_admin_request(db, db.get(User, 2), request.id) == ("A Flocki user · Private source title", "/people/201")
        assert resolve_admin_request(db, db.get(User, 3), request.id) is None
        assert resolve_admin_request(db, db.get(User, 4), request.id) is None
    visible.add(1)
    assert client.get(receipt, headers=USER).json() == {"status": "available", "path": "/people/201"}
    assert client.post(receipt + "/request", headers=USER).json() == {"status": "available", "path": "/people/201"}


def test_no_eligible_reviewer_does_not_claim_request_was_sent(client_and_setup):
    client, engine, visible = client_and_setup
    visible.remove(2)
    response = client.post(PATH + OWN + "/request", headers=USER)
    assert response.status_code == 409
    assert "No administrator" in response.json()["detail"]
    assert client.get(PATH + OWN, headers=USER).json() == {"status": "access_required", "requested": False}
    with Session(engine) as db:
        assert not list(db.scalars(select(AccessRequest)))
        assert not list(db.scalars(select(Notice)))
