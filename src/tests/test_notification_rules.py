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
from src.app.domain_events.router import may_dispatch_rule, recipient_user_ids, router, rule_contains_user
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
        db.add(GroupRole(id=1, name="Leader", is_leader=True, designation="main-leader"))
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
            types=[], groups=[], roles=[], people=[], channels=[], direct_messages=[], rules=[], can_manage=False, admin=False,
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


def test_dm_rules_allow_only_opted_in_verified_accounts_and_respect_group_scope(client_and_session):
    client, session = client_and_session
    with next(session()) as db:
        for uid, verified, install in ((3, True, "test"), (4, True, "test"),
                                       (5, True, "test"), (6, True, "old")):
            put_slack(db, f"link:{uid}", dict(uid=uid, member=f"UUSER{uid}", verified=verified, install=install))
        put_slack(db, "mute:3", dict(value=True))
        db.commit()
    all_dm = client.get(PATH, headers=ADMIN).json()["direct_messages"]
    assert {option["id"] for option in all_dm} == {"4", "5"}
    scoped = client.get(PATH, headers=LEADER).json()["direct_messages"]
    assert {option["id"] for option in scoped} == {"4"}
    for unknown in ("2", "3", "6", "UUSER4"):
        assert client.post(PATH, headers=ADMIN, json=payload(
            scope_id=None, event_type="person.created", target_kind="slack_dm", target_id=unknown)).status_code == 422
    assert client.post(PATH, headers=LEADER, json=payload(target_kind="slack_dm", target_id="5")).status_code == 422
    response = client.post(PATH, headers=ADMIN, json=payload(
        scope_id=None, event_type="person.created", target_kind="slack_dm", target_id="4"))
    assert response.status_code == 201
    with next(session()) as db:
        rule = db.get(Rule, response.json()["id"])
        assert may_dispatch_rule(db, rule)
        put_slack(db, "mute:4", dict(value=True))
        db.commit()
        assert not may_dispatch_rule(db, rule)



def test_group_recipient_queries_respect_scope_and_current_membership(client_and_session):
    client, session = client_and_session
    assert client.get(PATH, headers=LEADER).json()["roles"] == []
    for kind in ("role", "email_role", "slack_dm_role"):
        assert client.post(PATH, headers=ADMIN, json=payload(target_kind=kind, target_id="2")).status_code == 422
    assert client.post(PATH, headers=LEADER, json=payload(target_kind="group", target_id="2")).status_code == 422

    def create(actor, **kwargs):
        result = client.post(PATH, headers=actor, json=payload(**kwargs))
        assert result.status_code == 201
        return result.json()["id"]

    scopes = {
        create(LEADER, target_kind="group", target_id="1"): [2, 3, 4],
        create(LEADER, target_kind="slack_dm_group", target_id="1"): [2, 3, 4],
        create(ADMIN, scope_id=None, target_kind="group", target_id="2"): [5],
    }
    with next(session()) as db:
        for rule_id, member_ids in scopes.items():
            row = db.get(Rule, rule_id)
            assert may_dispatch_rule(db, row)
            assert recipient_user_ids(db, row) == member_ids
            assert recipient_user_ids(db, row, limit=1) == member_ids[:1]
            assert recipient_user_ids(db, row, after=member_ids[0]) == member_ids[1:]
            assert [i for i in range(1, 8) if rule_contains_user(db, row, i)] == member_ids
        db.get(User, 4).enabled = False
        db.commit()
        for rule_id in scopes:
            assert not rule_contains_user(db, db.get(Rule, rule_id), 4)


def test_activity_types_advertise_only_supported_filters(client_and_session):
    client, session = client_and_session
    with next(session()) as db:
        db.add_all([
            # The current code catalogue is authoritative during a rolling upgrade.
            EventType(key="service_plan.finalized", label="Service plan marked final", scope_kind="optional"),
            EventType(key="people_flow.task_assigned", label="People Flow task assigned", scope_kind="optional"),
        ])
        db.commit()
    catalogue = {item["key"]: item for item in client.get(PATH, headers=ADMIN).json()["types"]}
    assert catalogue["service_plan.finalized"]["filter_kinds"] == []
    assert catalogue["calendar.event_created"]["filter_kinds"] == ["group"]
    assert catalogue["people_flow.task_assigned"]["filter_kinds"] == ["group"]
    assert client.post(PATH, headers=ADMIN, json=payload(
        event_type="service_plan.finalized", scope_id=1)).status_code == 422
    assert client.post(PATH, headers=ADMIN, json=payload(
        event_type="service_plan.finalized", scope_id=None)).status_code == 201
    assert client.post(PATH, headers=ADMIN, json=payload(
        event_type="calendar.event_created", scope_id=None, scope_role_id=2)).status_code == 422
    role_filter = payload(event_type="people_flow.task_assigned", scope_id=None,
                          scope_role_id=2, target_kind="group", target_id="2")
    result = client.post(PATH, headers=ADMIN, json=role_filter)
    assert result.status_code == 422
    assert client.post(PATH, headers=LEADER, json=role_filter).status_code == 403
    assert client.post(PATH, headers=ADMIN, json={**role_filter, "scope_id": 1}).status_code == 422
    assert client.post(PATH, headers=ADMIN, json={**role_filter, "scope_role_id": 999}).status_code == 422


def test_scoped_service_rule_is_flagged_for_review_without_broadening(client_and_session):
    client, session = client_and_session
    with next(session()) as db:
        db.add(EventType(key="service_plan.finalized", label="Service plan marked final", scope_kind="global"))
        row = Rule(event_type="service_plan.finalized", scope_id=1, target_kind="person",
                   target_id="4", created_by=1, enabled=True)
        db.add(row)
        db.flush()
        rule_id = row.id
        db.commit()
        assert not may_dispatch_rule(db, row)
    saved, = client.get(PATH, headers=ADMIN).json()["rules"]
    assert saved["scope_id"] == 1 and saved["needs_review"] and not saved["enabled"]
    r = client.put(f"{PATH}/{rule_id}", headers=ADMIN,
                   json=payload(event_type="service_plan.finalized", scope_id=None, enabled=True))
    assert r.status_code == 200 and not r.json()["needs_review"] and r.json()["enabled"]


def test_email_template_permissions_and_compatibility(client_and_session):
    client, _ = client_and_session
    url = PATH + "/templates"
    data = dict(name="Calendar", subject="{{event.label}}", heading="Hello {{recipient.firstName}}",
                body="{{calendar.summary}}")
    assert client.post(url, headers=LEADER, json=data).status_code == 403
    template = client.post(url, headers=ADMIN, json=data).json()
    rule = payload(target_kind="email_group", target_id="1", template_id=template["id"])
    assert client.post(PATH, headers=LEADER, json=rule).status_code == 201
    rule.update(event_type="person.created", scope_id=None)
    assert client.post(PATH, headers=ADMIN, json=rule).status_code == 422
    item = f"{url}/{template['id']}"
    assert client.put(item, headers=ADMIN, json=dict(data, body="{{person.name}}")).status_code == 409
    assert client.delete(item, headers=ADMIN).status_code == 409


def test_email_render_and_disabled_provider(monkeypatch):
    from src.app.domain_events import email_templates, email_transport

    monkeypatch.delenv("FLOCKI_EMAIL_MODE", raising=False)
    assert email_transport.provider() is None
    template = email_templates.TemplateInput(name="Test", subject="{{event.label}}",
                                             heading="Notice", body="{{recipient.name}}")
    message = email_templates.render(template, {"event.label": "New\nnotice", "recipient.name": "<Alex>"},
                                     "test@example.org", "https://example.org")
    assert message.subject == "New notice"
    assert "&lt;Alex&gt;" in message.html and "<Alex>" in message.text


def test_versions_and_email_limits(client_and_session, monkeypatch):
    from src.app.domain_events.email_limits import reserve
    client, session = client_and_session
    url = PATH + "/templates"
    data = dict(name="Reminder", subject="Hello", heading="News", body="First")
    item = url + "/" + str(client.post(url, headers=ADMIN, json=data).json()["id"])
    assert client.put(item, headers=ADMIN, json=dict(data, body="Second")).status_code == 200
    history = client.get(item + "/versions", headers=ADMIN).json()
    assert [v["snapshot"]["body"] for v in history] == ["Second", "First"]
    assert client.get(item + "/versions", headers=LEADER).status_code == 403
    monkeypatch.setenv("FLOCKI_EMAIL_FEEDBACK_SECRET", "x" * 40)
    feedback = dict(email="bounce@example.org", reason="hard_bounce")
    assert client.post(PATH + "/email-feedback", json=feedback).status_code == 404
    assert client.post(PATH + "/email-feedback", json=feedback,
                       headers={"Authorization": "Bearer " + "x" * 40}).status_code == 404
    monkeypatch.setenv("FLOCKI_EMAIL_DAILY_LIMIT", "1")
    from src.app.domain_events.email_limits import digest
    from src.app.domain_events.models import EmailSuppression
    with next(session()) as db:
        db.add(EmailSuppression(digest=digest("bounce@example.org"), reason="hard_bounce"))
        db.commit()
        assert not reserve(db, "Bounce@example.org")
        assert reserve(db, "valid@example.org")
        assert not reserve(db, "other@example.org")


def test_unsubscribe_is_scoped_and_idempotent(client_and_session, monkeypatch):
    from src.app.domain_events.email_limits import with_unsubscribe
    from src.app.domain_events.email_transport import Message
    from src.app.notifications.models import Subscription

    client, session = client_and_session
    monkeypatch.setenv("FLOCKI_SECRET_KEY", "test-key")
    monkeypatch.setenv("FLOCKI_EMAIL_WEB_ORIGIN", "https://example.org")
    with next(session()) as db:
        db.get(User, 1).email = "alex@example.org"
        db.add_all([Subscription(user_id=uid, section=section)
                    for uid, section in [(1, "email"), (1, "services"), (2, "email")]])
        db.commit()
    message = with_unsubscribe(Message("alex@example.org", "Hello", "Hello", "<body>Hello</body>"), 1)
    token = message.text.split("#")[-1]
    assert "/unsubscribe#" + token in message.html
    url = PATH + "/email-unsubscribe"
    assert access_rule("POST", url, "src.app.domain_events.router") == "public"
    assert client.post(url, json={"token": "x" + token[1:], "choices": ["all"]}).status_code == 400
    assert client.post(url, json={"token": token, "choices": ["mute:group:9"]}).status_code == 422
    assert client.post(url, json={"token": token, "choices": ["mute:services"]}).status_code == 200
    with next(session()) as db:
        assert db.get(Subscription, (1, "email"))
        assert db.get(Subscription, (1, "mute:services"))
    for _ in range(2):
        assert client.post(url, json={"token": token, "choices": ["all"]}).json() == {"subscribed": False}
    with next(session()) as db:
        assert not db.get(Subscription, (1, "email"))
        assert db.get(Subscription, (1, "services"))
        assert db.get(Subscription, (2, "email"))


def test_email_team_opt_out_only_removes_that_route(client_and_session, monkeypatch):
    from types import SimpleNamespace
    from src.app.domain_events.dispatch import authorized_rule
    from src.app.domain_events.email_limits import with_unsubscribe
    from src.app.domain_events.email_transport import Message
    from src.app.domain_events.models import DomainEvent
    from src.app.notifications.models import now

    client, session = client_and_session
    monkeypatch.setenv("FLOCKI_SECRET_KEY", "test-key")
    monkeypatch.setenv("FLOCKI_EMAIL_WEB_ORIGIN", "https://example.org")
    with next(session()) as db:
        db.get(User, 4).email = "member@example.org"
        db.add(Rule(event_type="calendar.event_created", target_kind="email_group", target_id="1",
                    enabled=True, created_by=1))
        db.commit()
    job = SimpleNamespace(target_kind="email", target_id="4")
    event = DomainEvent(event_type="calendar.event_created", entity_id=1, created_at=now())
    with next(session()) as db:
        assert authorized_rule(db, job, event).target_kind == "email_group"
    message = with_unsubscribe(Message("member@example.org", "Hi", "Hi", "<body></body>"), 4, "1")
    token = message.text.split("#")[-1]
    options = client.post(PATH + "/email-options", json={"token": token}).json()
    assert [o["key"] for o in options if o["key"].startswith("mute:group:")] == ["mute:group:1"]
    assert client.post(PATH + "/email-unsubscribe", json={"token": token, "choices": ["mute:group:1"]}).status_code == 200
    with next(session()) as db:
        assert authorized_rule(db, job, event) is None
        db.add(Rule(event_type="calendar.event_created", target_kind="email", target_id="4",
                    enabled=True, created_by=1))
        db.commit()
        event.created_at = now()
        assert authorized_rule(db, job, event).target_kind == "email"


def test_admin_replay_cannot_resend_a_successful_delivery(client_and_session, monkeypatch):
    from src.app.domain_events.models import Delivery, DomainEvent
    from src.app.notifications.models import now

    client, session = client_and_session
    monkeypatch.setattr("src.app.domain_events.dispatch.slack_destination", lambda *_: ({"enabled": True}, None))
    monkeypatch.setattr("src.app.domain_events.router.may_dispatch_rule", lambda *_: True)
    with next(session()) as db:
        stamp = now()
        event = DomainEvent(event_type="person.created", entity_id=1, created_at=stamp, dispatched_at=stamp)
        db.add(event)
        db.flush()
        sent = Delivery(event_id=event.id, target_kind="person", target_id="1", status="sent")
        failed = Delivery(event_id=event.id, target_kind="channel", target_id="C_WELCOME", status="failed")
        db.add_all([
            Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True, created_by=1,
                 updated_at=stamp),
            Rule(event_type="person.created", target_kind="channel", target_id="C_WELCOME", enabled=True, created_by=1,
                 updated_at=stamp),
            sent, failed,
        ])
        db.commit()
        sent_id, failed_id = sent.id, failed.id
    assert client.post(f"{PATH}/deliveries/{sent_id}/replay", headers=ADMIN).status_code == 409
    assert client.post(f"{PATH}/deliveries/{failed_id}/replay", headers=LEADER).status_code == 403
    replayed = client.post(f"{PATH}/deliveries/{failed_id}/replay", headers=ADMIN)
    assert replayed.status_code == 200
    assert replayed.json() == {"id": failed_id, "status": "pending"}
    with next(session()) as db:
        assert db.get(Delivery, sent_id).status == "sent"
        assert db.get(Delivery, failed_id).status == "pending"
