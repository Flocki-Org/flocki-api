import pytest
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.access.models import PersonRole, Role, RoleGrant
from src.app.access.policy import rule as access_rule
from src.app.database import Base, get_db
from src.app.departments.models.database.models import AppRole, Department, DepartmentGroup, RoleAssignment
from src.app.domain_events.models import EventType, Rule
from src.app.domain_events.router import may_dispatch_rule, router
from src.app.groups.models.database.models import Group, GroupMembership, GroupRole
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor
from src.app.slack import put as put_slack
from src.app.users.models.database.models import User

PATH = "/notification-rules"
ADMIN, LEADER, ELDER, MEMBER, OUTSIDE, MINISTRY_LEADER = (
    {"x-test-actor": str(user_id)} for user_id in range(1, 7)
)


@pytest.fixture
def client_and_session():
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Person(id=i, first_name=f"Person {i}") for i in range(1, 7)])
        db.add_all([User(id=i, person_id=i, email=f"{i}@example.test") for i in range(1, 7)])
        db.add_all([Role(id=1, key="superadmin", name="Superadmin", name_key="superadmin"),
                    Role(id=2, key="elder", name="Elder", name_key="elder")])
        db.add_all([PersonRole(person_id=1, role_id=1), PersonRole(person_id=3, role_id=2)])
        db.add(RoleGrant(role_id=2, permission="notifications.manage", scope="group"))
        db.add(Department(id=1, name="Welcome ministry"))
        db.add_all([Group(id=1, name="Welcome team"), Group(id=2, name="Outside team")])
        db.add(DepartmentGroup(group_id=1, department_id=1))
        db.add(AppRole(id=1, name="Welcome ministry leader", kind="ministry_leader", department_id=1))
        db.add(RoleAssignment(role_id=1, person_id=6, scope_key="ministry"))
        db.add(GroupRole(id=1, name="Leader", is_leader=True))
        db.add_all([GroupMembership(group_id=1, person_id=2, role_id=1),
                    GroupMembership(group_id=1, person_id=3),
                    GroupMembership(group_id=1, person_id=4),
                    GroupMembership(group_id=2, person_id=5)])
        db.add_all([
            EventType(key="person.created", label="Person created", scope_kind="global"),
            EventType(key="calendar.event_created", label="Calendar event created", scope_kind="optional"),
        ])
        put_slack(db, "config", {"install": "test", "routes": [
            {"owner": "group:1", "channel": "C_WELCOME", "private": False},
            {"owner": "group:2", "channel": "C_OUTSIDE", "private": False},
            {"owner": "group:1", "channel": "C_PRIVATE_DMS_ONLY", "private": True},
        ]})
        db.commit()

    def session():
        with Session(engine) as db:
            yield db

    def actor(x_test_actor: int | None = Header(None), db=Depends(get_db)):
        user = db.get(User, x_test_actor) if x_test_actor else None
        if not user:
            raise HTTPException(401, "Sign in required")
        return user

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_sermon_actor] = actor
    with TestClient(app) as client:
        yield client, session
    engine.dispose()


def payload(**updates):
    return dict(dict(event_type="calendar.event_created", scope_id=1, target_kind="person",
                     target_id="4", enabled=True), **updates)


def test_admin_manages_mapped_channels_and_rules(client_and_session):
    client, _ = client_and_session
    assert access_rule("GET", PATH, "src.app.domain_events.router") == "independent"
    assert client.get(PATH).status_code == 401
    config = client.get(PATH, headers=ADMIN).json()
    assert config["admin"] and config["can_manage"]
    assert {p["id"] for p in config["people"]} == set("123456")
    assert {c["id"] for c in config["channels"]} == {"C_WELCOME", "C_OUTSIDE"}
    create = client.post(PATH, headers=ADMIN, json=payload(
        event_type="person.created", scope_id=None, target_kind="channel", target_id="C_WELCOME"))
    assert create.status_code == 201
    rule_id = create.json()["id"]
    assert client.put(f"{PATH}/{rule_id}", headers=ADMIN, json=payload(enabled=False)).json()["enabled"] is False
    assert client.delete(f"{PATH}/{rule_id}", headers=ADMIN).status_code == 204
    assert client.get(PATH, headers=ADMIN).json()["rules"] == []
    for value in (payload(event_type="missing"), payload(event_type="person.created"),
                  payload(target_kind="channel", target_id="C_UNKNOWN"),
                  payload(target_kind="person", target_id="999")):
        assert client.post(PATH, headers=ADMIN, json=value).status_code == 422


@pytest.mark.parametrize("headers", [LEADER, ELDER, MINISTRY_LEADER])
def test_delegation_exposes_only_managed_groups_and_active_members(client_and_session, headers):
    client, _ = client_and_session
    assert client.get(PATH + "?capability_only=true", headers=headers).json() == dict(can_manage=True, admin=False)
    visible = client.get(PATH, headers=headers).json()
    assert visible["groups"] == [{"id": 1, "label": "Welcome team"}]
    assert [item["key"] for item in visible["types"]] == ["calendar.event_created"]
    assert {p["id"] for p in visible["people"]} == {"2", "3", "4"}
    assert [c["id"] for c in visible["channels"]] == ["C_WELCOME"]
    own = client.post(PATH, headers=headers, json=payload(target_kind="channel", target_id="C_WELCOME"))
    assert own.status_code == 201
    other = client.post(PATH, headers=ADMIN, json=payload(scope_id=2, target_id="5"))
    assert client.get(PATH, headers=headers).json()["rules"] == [own.json()]
    assert client.post(PATH, headers=headers, json=payload(scope_id=None)).status_code == 403
    assert client.post(PATH, headers=headers, json=payload(scope_id=2, target_id="5")).status_code == 403
    assert client.post(PATH, headers=headers, json=payload(target_id="5")).status_code == 422
    assert client.post(PATH, headers=headers, json=payload(target_kind="channel", target_id="C_OUTSIDE")).status_code == 422
    other_id = other.json()["id"]
    assert client.put(f"{PATH}/{other_id}", headers=headers, json=payload()).status_code == 404
    assert client.delete(f"{PATH}/{other_id}", headers=headers).status_code == 404


def test_no_scope_leaks_or_changes_from_ordinary_accounts(client_and_session):
    client, _ = client_and_session
    for headers in (MEMBER, OUTSIDE):
        assert client.get(PATH, headers=headers).json() == dict(
            types=[], groups=[], people=[], channels=[], rules=[], can_manage=False, admin=False,
        )
        assert client.post(PATH, headers=headers, json=payload()).status_code == 403


def test_routing_rechecks_recipient_and_rule_author_at_dispatch(client_and_session):
    client, session = client_and_session
    person_rule = client.post(PATH, headers=LEADER, json=payload()).json()["id"]
    channel_rule = client.post(PATH, headers=LEADER, json=payload(
        target_kind="channel", target_id="C_WELCOME")).json()["id"]
    with next(session()) as db:
        assert may_dispatch_rule(db, db.get(Rule, person_rule))
        assert may_dispatch_rule(db, db.get(Rule, channel_rule))
        db.get(User, 4).enabled = False
        db.commit()
        assert not may_dispatch_rule(db, db.get(Rule, person_rule))
        assert may_dispatch_rule(db, db.get(Rule, channel_rule))
        put_slack(db, "config", {"install": "test", "routes": []})
        assert not may_dispatch_rule(db, db.get(Rule, channel_rule))
        db.rollback()
        db.get(GroupRole, 1).active = False
        db.commit()
        assert not may_dispatch_rule(db, db.get(Rule, channel_rule))
