import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.app.database import Base
from src.app.domain_events import dispatch, slack_transport
from src.app.domain_events.models import Delivery, DomainEvent, EventType, Rule
from src.app.domain_events.registry import CATALOG, publish, seed_catalogue
from src.app.model_registry import import_all_models
from src.app.notifications.models import Notice, now
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User


@pytest.fixture
def database(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'domain.db'}")
    import_all_models()
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        seed_catalogue(db)
        seed_catalogue(db)
        db.add(Person(id=1, first_name="Test"))
        db.flush()
        db.add(User(id=1, person_id=1, enabled=True))
        db.commit()
    yield engine
    engine.dispose()


def test_canonical_catalogue_and_rollback(database):
    with Session(database) as db:
        assert set(db.scalars(select(EventType.key))) == set(CATALOG)
        publish(db, "person.created", entity_id=1)
        db.rollback()
        assert not db.scalar(select(DomainEvent))
        with pytest.raises(KeyError):
            publish(db, "unregistered.event", entity_id=1)
        with pytest.raises(ValueError):
            publish(db, "person.created", entity_id=1, scope_id=1)


def test_older_rules_only_and_duplicate_destinations_act_once(database, monkeypatch):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "deliver_inbox", lambda db, target, event: "sent")
    monkeypatch.setattr(dispatch, "RULE_BATCH", 1)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        stamp = now()
        async with sessions.begin() as db:
            db.add_all([
                Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True,
                     updated_at=stamp-timedelta(seconds=1)),
                Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True,
                     updated_at=stamp-timedelta(seconds=1)),
                Rule(event_type="person.created", target_kind="person", target_id="2", enabled=True,
                     updated_at=stamp+timedelta(seconds=1)),
                DomainEvent(event_type="person.created", entity_id=1, created_at=stamp),
            ])
        for _ in range(3):
            async with sessions.begin() as db:
                assert await dispatch.fan_out_one(db)
        async with sessions.begin() as db:
            assert not await dispatch.fan_out_one(db)
            assert await dispatch.deliver_one(db)
            assert not await dispatch.deliver_one(db)
        async with sessions() as db:
            delivery, = list(await db.scalars(select(Delivery)))
            assert (delivery.target_id, delivery.status) == ("1", "sent")
        await engine.dispose()

    asyncio.run(verify())


def test_slack_retry_is_persistent_and_independent_of_inbox(database, monkeypatch):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({}, None))
    monkeypatch.setattr(dispatch, "deliver_inbox", lambda db, target, event: "sent")
    calls = []

    async def pretend(config, channel, *, label, trusted_members):
        calls.append((channel, label))
        raise slack_transport.SlackRetry(240)

    monkeypatch.setattr(slack_transport, "send_notice", pretend)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add_all([
                Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True),
                Rule(event_type="person.created", target_kind="channel", target_id="C123", enabled=True),
            ])
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            assert await dispatch.fan_out_one(db)
        t = now()
        for offset in [0, 0, 240, 480]:
            async with sessions.begin() as db:
                assert await dispatch.deliver_one(db, at=t+timedelta(seconds=offset))
        async with sessions.begin() as db:
            assert not await dispatch.deliver_one(db, at=t+timedelta(seconds=720))
            deliveries = {row.target_kind: row for row in await db.scalars(select(Delivery))}
            assert deliveries["person"].status == "sent"
            assert deliveries["channel"].status == "failed"
        assert calls == [("C123", "Person added")] * 3
        await engine.dispose()

    asyncio.run(verify())


def test_inbox_does_not_reveal_a_person_after_access_is_revoked(database, monkeypatch):
    from src.app.events import permissions
    from src.app.notifications import router

    original = router.grant_scopes
    with Session(database) as db:
        event = DomainEvent(event_type="person.created", entity_id=1)
        db.add(event)
        db.flush()
        assert dispatch.deliver_inbox(db, 1, event) == "blocked"
        monkeypatch.setattr(router, "grant_scopes",
                            lambda *a: {"global"} if a[-1] == "people.view" else original(*a))
        assert dispatch.deliver_inbox(db, 1, event) == "sent"
        db.flush()
        notice = db.scalar(select(Notice))
        service = dispatch_inbox_service(db)
        assert router.audiences(db, db.get(User, 1), service)(notice) == (None, "/people/1")
        monkeypatch.setattr(router, "grant_scopes", permissions.grant_scopes)
        assert router.audiences(db, db.get(User, 1), service)(notice) is None


def dispatch_inbox_service(db):
    from src.app.events.daos.eventDAO import EventDAO
    from src.app.events.services.eventService import EventService

    return EventService(EventDAO(db))
