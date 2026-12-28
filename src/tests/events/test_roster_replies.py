import asyncio
import re
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from src.app import slack
from src.app.access.policy import enforce_access
from src.app.database import Base, get_db
from src.app.departments.models.database.models import Department, DepartmentPerson
from src.app.domain_events import dispatch, email_transport, slack_transport
from src.app.domain_events.router import router as mail_router
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.database.models import EventType
from src.app.events.models.events import CreateEvent, UpdateOccurrence
from src.app.events.services.eventService import EventService
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.model_registry import import_all_models
from src.app.notifications.models import Notice, Subscription
from src.app.notifications.router import audiences
from src.app.people.models.database.models import Person
from src.app.rosters import delivery, replies, router
from src.app.rosters.models import DutyAssignment, DutyReply
from src.app.rosters.service import auto_accept, available
from src.app.seed import ReferenceSeed
from src.app.users.models.database.models import User
from src.app.users.services.authService import AuthService

DAY = date(2030, 1, 2)
ROOT = "/ministry-rosters"
MINE = ROOT + "/mine"
PREVIEW = ROOT + "/invitation/preview"
CONFIRM = ROOT + "/invitation/reply"
USER = {"Authorization": "Bearer 1"}
OTHER = {"Authorization": "Bearer 2"}
ANSWER = dict(date=DAY.isoformat(), time="09:00:00", response="tentative")


@pytest.fixture
def setup(tmp_path, monkeypatch):
    import_all_models()
    engine = create_engine(f"sqlite:///{tmp_path / 'replies.db'}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(replies, "local_now", lambda: datetime(2030, 1, 1, 10))
    monkeypatch.setenv("FLOCKI_EMAIL_WEB_ORIGIN", "https://church.example")
    monkeypatch.setenv("FLOCKI_SLACK_WEB_ORIGIN", "https://church.example")
    monkeypatch.setenv("FLOCKI_SECRET_KEY", "test-only-secret")
    mail = AsyncMock()
    monkeypatch.setattr(email_transport, "provider", lambda: mail)
    monkeypatch.setattr(slack_transport, "send_notice", AsyncMock())
    with Session(engine) as db:
        ReferenceSeed(db).seed()
        db.add_all([Department(id=42, name="Welcome", roster_enabled=True),
                    Group(id=40, department_id=42, name="Blue", status="active")])
        for pid in [1, 2, 3]:
            email = f"member{pid}@example.org"
            db.add(Person(id=pid, first_name=f"Person {pid}", email=email))
            db.add(DepartmentPerson(department_id=42, person_id=pid))
            if pid < 3:
                db.add(User(id=pid, person_id=pid, email=email, enabled=True))
                db.add(GroupMembership(group_id=40, person_id=pid))
        db.commit()

        def session():
            with Session(engine) as connection:
                yield connection

        app = FastAPI(dependencies=[Depends(enforce_access)])
        app.include_router(router.router)
        app.include_router(mail_router)
        app.dependency_overrides[get_db] = session
        app.dependency_overrides[AuthService] = lambda: SimpleNamespace(
            get_current_user=lambda token: SimpleNamespace(person_id=int(token), user_id=int(token)))
        with TestClient(app) as client:
            yield db, client, mail
    engine.dispose()


def duty(db, pid=1, day=DAY, **kwargs):
    slot = DutyAssignment(department_id=42, person_id=pid, duty_date=day, start_time=time(9) if day else None,
                          label="Welcome <desk>", **kwargs)
    db.add(slot)
    db.flush()
    replies.publish_duty(db, slot)
    db.commit()
    return slot.id


def drain(db):
    async def run():
        engine = dispatch.make_engine(db.get_bind().url)
        try:
            sessions = async_sessionmaker(engine)
            for _ in range(10):
                if not await delivery.deliver_due(sessions):
                    return
            pytest.fail("outbox did not drain")
        finally:
            await engine.dispose()
    db.commit()
    asyncio.run(run())
    db.expire_all()


def test_own_window_team_independence_and_change_requires_correct_account(setup):
    db, client, _ = setup
    direct = duty(db, note="Bring the printed order")
    team = duty(db, None, group_id=40)
    later = duty(db, day=date(2030, 1, 31))
    duty(db, day=date(2030, 1, 1))  # Already started
    duty(db, 2)
    assert client.get(MINE).status_code == 401
    assert client.get(MINE + "?count_only=true").status_code == 401
    window = client.get(MINE, headers=USER).json()
    assert (window["start"], window["end"]) == ("2030-01-01", "2030-01-30")
    assert [row["id"] for row in window["assignments"]] == [direct, team]
    assert window["assignments"][1]["team"] == "Blue"
    assert window["assignments"][0]["note"] == "Bring the printed order"
    assert "note" not in window["assignments"][1]
    assert client.get(MINE + "?count_only=true", headers=USER).json() == {"count": 2}
    assert client.get(MINE + "?count_only=true&offset=30", headers=USER).json() == {"count": 1}
    assert [row["id"] for row in client.get(MINE + "?offset=30", headers=USER).json()["assignments"]] == [later]
    payload = dict(ANSWER, revision=1)
    assert client.post(f"{MINE}/{direct}", headers=OTHER, json=payload).status_code == 404
    assert client.post(f"{MINE}/{direct}", headers=USER, json=dict(payload, revision=3)).status_code == 409
    assert client.post(f"{MINE}/{team}", headers=USER, json=payload).json()["response"] == "tentative"
    assert client.get(MINE + "?count_only=true", headers=USER).json() == {"count": 1}
    assert client.post(f"{MINE}/{team}", headers=OTHER, json=dict(payload, response="declined")).is_success
    assert client.post(f"{MINE}/{team}", headers=USER, json=dict(payload, response="accepted")).is_success
    slot = db.get(DutyAssignment, team)
    assert [a["response"] for a in router.view(db, slot, editor=True)["team_replies"]] == ["accepted", "declined"]
    assert router.view(db, slot)["team_replies"] == []
    db.scalar(select(GroupMembership).where(GroupMembership.person_id == 1)).status = "inactive"
    db.commit()
    assert client.post(f"{MINE}/{team}", headers=USER, json=payload).status_code == 404


def test_email_without_account_requires_confirmation_and_supports_opt_out(setup):
    db, client, mail = setup
    slot = duty(db, 3, note="Romans 8:1–11 <not markup>")
    drain(db)
    sent = mail.send.await_args.args[0]
    assert sent.recipient == "member3@example.org" and "Welcome &lt;desk&gt;" in sent.html
    assert "Romans 8:1–11 &lt;not markup&gt;" in sent.html
    assert "Romans 8:1–11 <not markup>" in sent.text
    actions = re.findall(r"/roster-reply#(\w+)\.([\w-]+)", sent.html)
    assert [choice for choice, _ in actions] == ["accepted", "tentative", "declined"]
    token, = set(token for _, token in actions)
    assert db.get(DutyReply, (slot, 3)).token_hash != token
    for _ in range(2):
        result = client.post(PREVIEW, json=dict(token=token))
        assert result.status_code == 200 and result.headers["cache-control"] == "private, no-store"
        assert set(result.json()) == {"label", "ministry", "team", "date", "time", "service", "note", "display_locale"}
        assert result.json()["display_locale"] == "en"
        assert result.json()["note"] == "Romans 8:1–11 <not markup>"
    assert client.get(CONFIRM).status_code == 405
    assert client.post(CONFIRM, json=dict(ANSWER, token="a" * 43)).status_code == 410
    assert client.post(CONFIRM, json=dict(ANSWER, token=token, response="unknown")).status_code == 422
    assert client.post(CONFIRM, json=dict(ANSWER, token=token)).json() == {"response": "tentative"}
    assert client.post(CONFIRM, json=dict(ANSWER, token=token, response="accepted")).status_code == 410
    assert client.post(PREVIEW, json=dict(token=token)).status_code == 410
    unsubscribe = re.search(r"/unsubscribe#([^\"]+)", sent.html)[1]
    assert client.post("/notification-rules/email-unsubscribe",
                       json=dict(token=unsubscribe, choices=["mute:rosters"])).is_success
    duty(db, 3)
    drain(db)
    assert mail.send.await_count == 1


def test_verified_profile_slack_dm_and_revocation(setup):
    db, client, mail = setup
    from src.app.domain_events.email_limits import digest
    slack.put(db, "config", dict(enabled=True, install="one", token="test"))
    slack.put(db, "person-link:3", dict(install="one", member="U3", person_id=3, verified=True,
                                       email_digest=digest("member3@example.org")))
    duty(db, 3)
    drain(db)
    send = slack_transport.send_notice
    assert send.await_args.args[1] == "U3" and send.await_args.kwargs["direct_message"]
    assert not mail.send.await_count
    links = send.await_args.kwargs["roster_links"]
    assert len(links) == 3
    token = links[0][1].split(".")[-1]
    assert client.post(PREVIEW, json=dict(token=token)).is_success
    slack.put(db, "person-link:3", {})
    db.commit()
    assert client.post(CONFIRM, json=dict(ANSWER, token=token)).status_code == 410


def test_account_invitation_consumed_by_signed_in_reply_and_inbox_rechecked(setup):
    db, client, mail = setup
    db.add(Subscription(user_id=1, section="email"))
    slot = duty(db)
    drain(db)
    token = re.search(r"#accepted\.([\w-]+)", mail.send.await_args.args[0].html)[1]
    notice = db.scalar(select(Notice).where(Notice.target_id == slot))
    service = EventService(EventDAO(db))
    assert audiences(db, db.get(User, 1), service)(notice)[1] == "/my-assignments?offset=0"
    assert client.post(f"{MINE}/{slot}", headers=USER, json=dict(ANSWER, revision=1, response="declined")).is_success
    assert client.post(CONFIRM, json=dict(ANSWER, token=token)).status_code == 410
    db.expire_all()
    assert not available(db.get(DutyAssignment, slot))
    assert not audiences(db, db.get(User, 1), service)(notice)
    assert client.post(f"{MINE}/{slot}", headers=USER, json=dict(ANSWER, revision=1, response="accepted")).is_success
    db.expire_all()
    assert available(db.get(DutyAssignment, slot))


def test_linked_service_follows_moves_and_blocks_cancelled_or_stale_replies(setup):
    db, client, mail = setup
    service = EventService(EventDAO(db))
    event_type = db.scalar(select(EventType).where(EventType.name == "Sunday Service"))
    series = service.create(CreateEvent(event_type_id=event_type.id, title="Evening", start_date=DAY,
                                        start_time=time(9), end_time=time(10)))
    db.add(Subscription(user_id=1, section="email"))
    slot = duty(db, day=None, service_series_id=series.id, service_original_date=DAY)
    drain(db)
    token = re.search(r"#accepted\.([\w-]+)", mail.send.await_args.args[0].html)[1]
    service.update_occurrence(series.id, DAY, UpdateOccurrence(date=DAY + timedelta(days=2)))
    row, = client.get(MINE, headers=USER).json()["assignments"]
    assert row["id"] == slot and row["date"] == "2030-01-04"
    assert client.post(CONFIRM, json=dict(ANSWER, token=token)).status_code == 409
    db.get(DutyAssignment, slot).state = "cancelled"
    db.commit()
    assert client.post(PREVIEW, json=dict(token=token)).status_code == 410
    assert client.get(MINE, headers=USER).json()["assignments"] == []


def test_pending_legacy_and_opt_out_are_distinct_from_acceptance(setup):
    db, client, mail = setup
    slot = DutyAssignment(department_id=42, person_id=1, label="Legacy", duty_date=DAY)
    auto_accept(slot)
    db.add(slot)
    db.commit()
    assert client.get(MINE, headers=USER).json()["assignments"][0]["response"] is None
    assert not db.scalar(select(DutyReply))
    duty(db)  # No email subscription
    db.add_all([Subscription(user_id=2, section=s) for s in ("email", "mute:rosters")])
    duty(db, 2)
    drain(db)
    mail.send.assert_not_awaited()


def test_decline_via_slack_and_change_only_in_flocki(setup):
    db, client, mail = setup
    slack.put(db, "config", dict(enabled=True, install="one", token="test"))
    slack.put(db, "link:1", dict(install="one", member="U1", uid=1, verified=True))
    db.add(Subscription(user_id=1, section="email"))
    slot = duty(db)
    drain(db)
    actions = slack_transport.send_notice.await_args.kwargs["roster_links"]
    token = actions[-1][1].split(".")[-1]
    payload = dict(ANSWER, token=token, response="declined")
    assert client.post(CONFIRM, json=payload).json() == {"response": "declined"}
    assert client.post(CONFIRM, json=dict(payload, response="accepted")).status_code == 410
    assert client.post(f"{MINE}/{slot}", json=dict(ANSWER, revision=1)).status_code == 401
    assert client.post(f"{MINE}/{slot}", headers=USER, json=dict(ANSWER, revision=1)).is_success
    mail.send.assert_not_awaited()


def test_publish_rollback_and_reassignment_invalidate_invitation(setup, monkeypatch):
    db, client, mail = setup
    monkeypatch.setattr(router, "require_roster", lambda *_a, **_kw: (db.get(Department, 42), True))
    service = EventService(EventDAO(db))
    draft = router.create_slot(42, router.DutyInput(label="Welcome", person_id=3, duty_date=DAY), None, service)
    assert not db.scalar(select(DutyReply))
    row = db.get(DutyAssignment, draft["id"])
    replies.publish_duty(db, row)
    db.rollback()
    assert not db.scalar(select(DutyReply))
    published, = router.publish(42, router.Batch(slots=[draft]), None, service)
    drain(db)
    token = re.search(r"#accepted\.([\w-]+)", mail.send.await_args.args[0].html)[1]
    assert client.post(PREVIEW, json=dict(token=token)).is_success
    new = router.edit_slot(42, published["id"], router.DutyChange(
        label="Welcome", person_id=2, duty_date=DAY, revision=published["revision"]), None, service)
    assert new["state"] == "draft"
    router.publish(42, router.Batch(slots=[new]), None, service)
    assert client.post(PREVIEW, json=dict(token=token)).status_code == 410
    assert not db.get(DutyReply, (published["id"], 3))
    assert db.get(DutyReply, (published["id"], 2)).response is None


def test_blocked_slack_falls_back_to_email_and_link_expires_at_start(setup, monkeypatch):
    db, client, mail = setup
    db.add(Subscription(user_id=1, section="email"))
    slack.put(db, "config", dict(enabled=True, install="one", token="test"))
    slack.put(db, "link:1", dict(install="one", member="U1", uid=1, verified=True))
    slack_transport.send_notice.side_effect = slack_transport.SlackBlocked()
    duty(db)
    drain(db)
    token = re.search(r"#accepted\.([\w-]+)", mail.send.await_args.args[0].html)[1]
    assert client.post(PREVIEW, json=dict(token=token)).is_success
    monkeypatch.setattr(replies, "local_now", lambda: datetime.combine(DAY, time(9)))
    assert client.post(CONFIRM, json=dict(ANSWER, token=token)).status_code == 410


def test_existing_person_and_team_invitations_follow_account_link_without_republishing(setup):
    db, client, _ = setup
    db.add(GroupMembership(group_id=40, person_id=3))
    direct = duty(db, 3)
    team = duty(db, None, group_id=40)

    def details(key):
        return router.view(db, db.get(DutyAssignment, key), editor=True)

    assert details(direct)["response_expected"] is False
    assert [m["response_expected"] for m in details(team)["team_replies"]] == [True, True, False]
    assert router.view(db, db.get(DutyAssignment, direct), hide_reply=True)["response_expected"] is None
    account = User(id=3, person_id=3, enabled=False, email="member3@example.org")
    db.add(account)
    db.commit()
    assert details(direct)["response_expected"] is False
    account.enabled = True
    db.commit()
    assert details(direct)["response_expected"] is True
    assert all(m["response_expected"] for m in details(team)["team_replies"])
    headers = {"Authorization": "Bearer 3"}
    assignments = client.get(MINE, headers=headers).json()["assignments"]
    assert {a["id"] for a in assignments} == {direct, team}
    for a in assignments:
        assert a["response"] is None
        payload = dict(ANSWER, revision=a["revision"], response="accepted")
        assert client.post(f"{MINE}/{a['id']}", headers=headers, json=payload).is_success
    db.expire_all()
    assert details(direct)["response"] == "accepted"
    assert details(team)["team_replies"][-1]["response"] == "accepted"


def test_invitation_follows_person_language_and_keeps_original_date_and_actions(setup):
    db, client, mail = setup
    db.get(Person, 3).preferred_language = "Deutsch"
    db.commit()
    slot = duty(db, 3, note="Bring the blue folder")
    drain(db)
    sent = mail.send.await_args.args[0]
    assert "Zusagen" in sent.html and "Bring the blue folder" in sent.text
    assert "Januar" in sent.text
    token = re.search(r"/roster-reply#accepted\.([\w-]+)", sent.html)[1]
    assert db.get(DutyReply, (slot, 3)).delivery_locale == "de"
    assert client.post(PREVIEW, json={"token": token}).json()["display_locale"] == "de"
    assert client.post(CONFIRM, json=dict(ANSWER, token=token, response="accepted")).json() == {"response": "accepted"}
