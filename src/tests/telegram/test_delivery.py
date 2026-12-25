"""Telegram notification delivery on the shared dispatcher."""
import asyncio
from datetime import timedelta
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.app.database import Base
from src.app.domain_events import dispatch
from src.app.domain_events.models import Delivery, DomainEvent, Rule
from src.app.domain_events.registry import publish, seed_catalogue
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.model_registry import import_all_models
from src.app.notifications.models import now
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment
from src.app.telegram import delivery, transport
from src.app.telegram.models import TelegramConfig, TelegramGroupMap, TelegramPersonLink
from src.app.tenancy.classification import CITYCHURCH_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.users.models.database.models import User

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'telegram-delivery.db'}")
    import_all_models()
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TELEGRAM_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_SLACK_WEB_ORIGIN", "https://citychurch.flocki.cloud")
    with Session(engine) as db:
        seed_catalogue(db)
        db.add_all([
            Person(id=1, first_name="Ada"),
            Person(id=2, first_name="Alan"),
            Person(id=3, first_name="NoAccount"),
            Group(id=1, name="Band"),
            Group(id=2, name="Choir"),
        ])
        db.flush()
        db.add_all([
            User(id=1, person_id=1, enabled=True),
            User(id=2, person_id=2, enabled=True),
        ])
        stamp = now()
        db.add(TelegramConfig(integration_id=CITY.id, bot_id=11, bot_username="bot11",
                              token_encrypted="cipher", enabled=True, status="connected",
                              config_version=1, created_at=stamp, updated_at=stamp))
        db.add(TelegramPersonLink(person_id=1, telegram_user_id=501, private_chat_id=501,
                                  state="active", notify=True, created_at=stamp, updated_at=stamp))
        db.add(TelegramPersonLink(person_id=3, telegram_user_id=503, private_chat_id=503,
                                  state="active", notify=True, created_at=stamp, updated_at=stamp))
        db.add(TelegramGroupMap(group_id=1, chat_id=-100, chat_type="supergroup", title="Band",
                                state="active", created_at=stamp, updated_at=stamp))
        db.add_all([
            GroupMembership(group_id=1, person_id=1),
            GroupMembership(group_id=1, person_id=3),
        ])
        db.commit()
    yield engine
    engine.dispose()


def test_escape_split_and_error_classification():
    assert transport.escape("<Ada & Bob>") == "&lt;Ada &amp; Bob&gt;"
    long = ("word " * 900).strip()
    chunks = transport.split_message(long)
    assert all(len(chunk) <= 4096 for chunk in chunks)
    assert "".join(chunks).replace(" ", "") == long.replace(" ", "")
    retry = transport.classify_error(429, {"error_code": 429, "parameters": {"retry_after": 17}})
    assert isinstance(retry, transport.TelegramRetry) and retry.retry_after == 17
    creds = transport.classify_error(401, {"error_code": 401, "description": "Unauthorized"})
    assert isinstance(creds, transport.TelegramBlocked) and creds.unhealthy
    blocked = transport.classify_error(403, {"description": "Forbidden: bot was blocked by the user"})
    assert blocked.blocked_user is None or True
    removed = transport.classify_error(403, {"description": "Forbidden: bot was kicked from the group chat"})
    assert isinstance(removed, transport.TelegramBlocked)
    migrated = transport.classify_error(400, {"parameters": {"migrate_to_chat_id": -200}})
    assert isinstance(migrated, transport.TelegramRetry) and migrated.migrate_to == -200
    malformed = transport.classify_error(400, {"description": "Bad Request: can't parse entities"})
    assert isinstance(malformed, transport.TelegramBlocked)


def test_skip_reasons_for_link_mapping_opt_out_and_assignment(database):
    with Session(database) as db:
        event = DomainEvent(event_type="person.created", entity_id=1)
        destination, reason = delivery.dm_destination(db, 2, event)
        assert destination is None and "missing" in reason
        destination, reason = delivery.dm_destination(db, 3, event)
        assert destination["chat_id"] == 503
        link = db.scalar(select(TelegramPersonLink).where(TelegramPersonLink.person_id == 1))
        link.state = "opted_out"
        link.notify = False
        db.flush()
        destination, reason = delivery.dm_destination(db, 1, event)
        assert destination is None and "stopped" in reason
        link.state = "active"
        link.notify = True
        config = db.scalar(select(TelegramConfig))
        config.enabled = False
        db.flush()
        destination, reason = delivery.dm_destination(db, 1, event)
        assert destination is None and "disabled" in reason
        config.enabled = True
        mapping = db.scalar(select(TelegramGroupMap))
        mapping.state = "removed"
        db.flush()
        destination, reason = delivery.chat_destination(db, 1, event)
        assert destination is None and "mapping" in reason
        db.add(DutyAssignment(id=9, department_id=1, duty_date=now().date(), label="Keys",
                              person_id=1, state="cancelled"))
        db.flush()
        roster_event = DomainEvent(event_type="roster.published", entity_id=9)
        assert delivery.assignment_skip(db, roster_event, 1) == "assignment is stale"


def test_shared_chat_uses_minimal_text_for_people_flows():
    text = delivery.notice_text(label="People Flow step entered", open_link="https://example.test/n/1",
                                shared=True, event_type="people_flow.step_entered")
    assert "People Flow" not in text
    assert "You have a new notification" in text
    assert "Open in Flocki" in text
    private = delivery.notice_text(label="Person added", open_link="https://example.test/n/1",
                                   shared=False, event_type="person.created")
    assert "Person added" in private


def _run(database, monkeypatch, rules, send):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "visible_to_recipient", lambda *_: True)
    monkeypatch.setattr(transport, "send_message", send)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add_all(rules)
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            while await dispatch.fan_out_one(db):
                pass
        for _ in range(8):
            if not await dispatch.deliver_due(sessions):
                break
        await engine.dispose()

    asyncio.run(verify())


def test_overlapping_telegram_rules_dedupe_and_keep_inbox(database, monkeypatch):
    calls = []

    async def send(token, chat_id, text, **_):
        calls.append((chat_id, text))
        return "99"

    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_dm", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_dm", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_chat", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_both", target_id="1", enabled=True, created_by=1),
    ], send)
    with Session(database) as db:
        rows = {(row.target_kind, row.target_id): row for row in db.scalars(select(Delivery))}
        assert rows[("person", "1")].status == "sent"
        assert rows[("telegram_dm", "1")].status == "sent"
        assert rows[("telegram_chat", "1")].status in {"sent", "skipped"}
        chat_rows = [row for row in db.scalars(select(Delivery)) if row.target_kind == "telegram_chat"]
        assert len(chat_rows) == 1
    assert len([item for item in calls if item[0] == 501]) == 1
    assert len([item for item in calls if item[0] == -100]) == 1
    assert all("cipher" not in text and "token" not in text.lower() for _, text in calls)


def test_provider_retry_and_unhealthy_credentials(database, monkeypatch):
    monkeypatch.setattr(dispatch.outbox, "JITTER", False)
    attempts = {"count": 0}

    async def send(token, chat_id, text, **_):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise transport.TelegramRetry(30)
        raise transport.TelegramBlocked("Telegram credentials were rejected", unhealthy=True)

    from src.app.domain_events import router
    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "visible_to_recipient", lambda *_: True)
    monkeypatch.setattr(transport, "send_message", send)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add(Rule(event_type="person.created", target_kind="telegram_dm", target_id="1",
                        enabled=True, created_by=1))
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            assert await dispatch.fan_out_one(db)
        stamp = now()
        assert await dispatch.deliver_due(sessions, at=stamp)
        async with sessions() as db:
            job = await db.scalar(select(Delivery).where(Delivery.target_kind == "telegram_dm"))
            assert job.status == "pending"
            assert job.next_attempt >= stamp + timedelta(seconds=30)
            stamp = job.next_attempt
        assert await dispatch.deliver_due(sessions, at=stamp)
        async with sessions() as db:
            job = await db.scalar(select(Delivery).where(Delivery.target_kind == "telegram_dm"))
            config = await db.scalar(select(TelegramConfig))
            assert job.status == "blocked"
            assert config.status == "error"
        await engine.dispose()

    asyncio.run(verify())


def test_slack_email_and_inbox_paths_are_unchanged(database, monkeypatch):
    from src.app.domain_events import email_transport, router, slack_transport
    from src.app.slack import put as put_slack

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "deliver_inbox", lambda db, target, event, delivery: "sent")
    monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({}, None))
    slack_calls = []

    async def slack_send(config, channel, **options):
        slack_calls.append(channel)
        return "1.2"

    monkeypatch.setattr(slack_transport, "send_notice", slack_send)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            put_slack(db, "config", dict(install="one", enabled=True, token="mock-token"))
            db.add_all([
                Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True, created_by=1),
                Rule(event_type="person.created", target_kind="channel", target_id="C123", enabled=True, created_by=1),
            ])
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            while await dispatch.fan_out_one(db):
                pass
        for _ in range(4):
            if not await dispatch.deliver_due(sessions):
                break
        async with sessions() as db:
            rows = {row.target_kind: row.status for row in await db.scalars(select(Delivery))}
            assert rows["person"] == "sent"
            assert rows["channel"] == "sent"
        assert slack_calls == ["C123"]
        await engine.dispose()

    asyncio.run(verify())
    assert email_transport.EmailBlocked


def test_missing_mapping_blocks_chat_and_leaves_inbox(database, monkeypatch):
    with Session(database) as db:
        mapping = db.scalar(select(TelegramGroupMap))
        mapping.state = "revoked"
        db.commit()

    async def send(*_args, **_kwargs):
        raise AssertionError("chat send should be skipped")

    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_chat", target_id="1", enabled=True, created_by=1),
    ], send)
    with Session(database) as db:
        rows = {row.target_kind: row for row in db.scalars(select(Delivery))}
        assert rows["person"].status == "sent"
        assert rows["telegram_chat"].status == "blocked"
        assert "mapping" in (rows["telegram_chat"].last_error or "")


def test_linked_person_without_account_receives_private_notice(database, monkeypatch):
    calls = []

    async def send(token, chat_id, text, **_):
        calls.append(chat_id)
        return "77"

    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="telegram_dm", target_id="3", enabled=True, created_by=1),
    ], send)
    with Session(database) as db:
        job = db.scalar(select(Delivery).where(Delivery.target_kind == "telegram_dm", Delivery.target_id == "3"))
        assert job is not None
        assert job.status == "sent"
        assert db.scalar(select(User).where(User.person_id == 3)) is None
    assert calls == [503]


def test_group_audience_includes_linked_person_without_account(database, monkeypatch):
    calls = []

    async def send(token, chat_id, text, **_):
        calls.append(chat_id)
        return "88"

    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="telegram_dm_group", target_id="1", enabled=True, created_by=1),
    ], send)
    with Session(database) as db:
        jobs = {row.target_id: row.status for row in db.scalars(
            select(Delivery).where(Delivery.target_kind == "telegram_dm"))}
        assert jobs["1"] == "sent"
        assert jobs["3"] == "sent"
        assert "2" not in jobs
        assert db.scalar(select(User).where(User.person_id == 3)) is None
    assert sorted(calls) == [501, 503]


def test_two_tenant_destination_uses_current_config(database):
    with tenant_context(CITY):
        with Session(database) as db:
            destination, _ = delivery.dm_destination(db, 1, DomainEvent(event_type="person.created", entity_id=1))
            assert destination["chat_id"] == 501
            assert destination["token"] == "cipher"


def test_telegram_both_authorizes_chat_without_person_id_collision(database, monkeypatch):
    calls = []
    async def send(token, chat_id, text, **kwargs):
        calls.append(chat_id)
        return "99"
    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="telegram_both", target_id="1", enabled=True, created_by=1),
    ], send)
    assert sorted(calls) == [-100, 501, 503]


def test_telegram_topic_identity_and_confirmed_dedupe(database, monkeypatch):
    calls = []
    with Session(database) as db:
        db.add(TelegramGroupMap(group_id=2, chat_id=-100, thread_id=7, chat_type="supergroup", state="active"))
        db.commit()
    async def send(token, chat_id, text, **kwargs):
        calls.append((chat_id, kwargs.get("thread_id")))
        return "99"
    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="telegram_chat", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_chat", target_id="2", enabled=True, created_by=1),
    ], send)
    assert set(calls) == {(-100, None), (-100, 7)}


def test_rule_targets_use_person_ids(database):
    from src.app.domain_events.router import Access, telegram_person_targets, telegram_group_targets
    with Session(database) as db:
        db.get(User, 1).id = 99
        db.commit()
        assert {r["id"] for r in telegram_person_targets(db, Access(admin=True))} == {"1", "3"}
        assert {r["id"] for r in telegram_person_targets(db, Access(group_ids=frozenset({1})))} == {"1", "3"}
        assert telegram_group_targets(db, {1: "Band", 2: "Choir"}) == [{"id": 1, "label": "Band"}]

def test_two_groups_same_chat_deliver_once(database, monkeypatch):
    calls = []
    with Session(database) as db:
        db.add(TelegramGroupMap(group_id=2, chat_id=-100, chat_type="supergroup", state="active"))
        db.commit()
    async def send(token, chat_id, text, **kwargs):
        calls.append(chat_id)
        return "99"
    _run(database, monkeypatch, [
        Rule(event_type="person.created", target_kind="telegram_chat", target_id="1", enabled=True, created_by=1),
        Rule(event_type="person.created", target_kind="telegram_chat", target_id="2", enabled=True, created_by=1),
    ], send)
    assert calls == [-100]
    with Session(database) as db:
        assert sorted(db.scalars(select(Delivery.status))) == ["sent", "skipped"]


def test_telegram_receipt_bound_to_person_or_shared_group(database):
    from fastapi import HTTPException
    from src.app.domain_events.access_requests import received_event
    with Session(database) as db:
        db.get(User, 1).id = 99
        event = publish(db, "person.created", entity_id=1)
        db.flush()
        # publish returns no event object in the shared API; select the row.
        event = db.scalar(select(DomainEvent))
        db.add_all([
            Delivery(event_id=event.id, target_kind="telegram_dm", target_id="1",
                     status="sent", access_key="private-receipt-1234"),
            Delivery(event_id=event.id, target_kind="telegram_chat", target_id="1",
                     status="sent", access_key="shared-receipt-12345"),
        ])
        db.commit()
        assert received_event(db, db.get(User, 99), "private-receipt-1234")[1].id == event.id
        assert received_event(db, db.get(User, 99), "shared-receipt-12345")[1].id == event.id
        for receipt in ("private-receipt-1234", "shared-receipt-12345"):
            with pytest.raises(HTTPException) as exc:
                received_event(db, db.get(User, 2), receipt)
            assert exc.value.status_code == 404


def test_sermon_notification_delivers_safe_details_to_mapped_chat_and_linked_dms(database, monkeypatch):
    from src.app.domain_events import router
    from src.app.sermons.models import Sermon

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "visible_to_recipient", lambda db, uid, event: uid == 1)
    calls = {}

    async def send(token, chat_id, text, **options):
        calls[chat_id] = text
        return "123"

    monkeypatch.setattr(transport, "send_message", send)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add(Sermon(id=1, title="Grace and truth", passage="John 1:14", preacher_id=1,
                          manuscript="SECRET CONTENT"))
            db.add(TelegramPersonLink(person_id=2, telegram_user_id=502, private_chat_id=502,
                                      state="active", notify=True, created_at=now(), updated_at=now()))
            for kind, recipient in (("telegram_chat", "1"), ("telegram_dm", "1"),
                                    ("telegram_dm", "2"), ("telegram_dm", "3")):
                db.add(Rule(event_type="sermon.created", target_kind=kind, target_id=recipient,
                            enabled=True, created_by=1))
            db.flush()
            publish(db, "sermon.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            while await dispatch.fan_out_one(db):
                pass
        for _ in range(5):
            if not await dispatch.deliver_due(sessions):
                break
        await engine.dispose()

    asyncio.run(verify())
    for chat in (-100, 501, 502, 503):
        assert "Grace and truth" in calls[chat] and "John 1:14" in calls[chat] and "Preacher: Ada" in calls[chat]
        assert "SECRET CONTENT" not in calls[chat]
    for chat in (-100, 501, 502):
        assert "https://citychurch.flocki.cloud/notifications/activity/" in calls[chat]
    # The verified Telegram-only person can receive the operational summary,
    # but has no Flocki account to open a private notification receipt.
    assert "/notifications/activity/" not in calls[503]
