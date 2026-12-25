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
    monkeypatch.setattr(dispatch, "deliver_inbox", lambda db, target, event, delivery: "sent")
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
        assert await dispatch.deliver_due(sessions)
        assert not await dispatch.deliver_due(sessions)
        async with sessions() as db:
            delivery, = list(await db.scalars(select(Delivery)))
            assert (delivery.target_id, delivery.status) == ("1", "sent")
        await engine.dispose()

    asyncio.run(verify())


def test_slack_retry_is_persistent_and_independent_of_inbox(database, monkeypatch):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({}, None))
    monkeypatch.setattr(dispatch, "deliver_inbox", lambda db, target, event, delivery: "sent")
    monkeypatch.setattr(dispatch.outbox, "JITTER", False)
    calls = []

    async def pretend(config, channel, *, label, trusted_members=None, direct_message=False, **_):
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
        stamp = t
        for _ in range(dispatch.MAX_ATTEMPTS + 2):
            assert await dispatch.deliver_due(sessions, at=stamp)
            async with sessions() as db:
                channel = await db.scalar(select(Delivery).where(Delivery.target_kind == "channel"))
                if channel.status == "failed":
                    break
                stamp = max(stamp, channel.next_attempt or stamp)
        else:
            raise AssertionError("channel delivery did not reach a terminal failure")
        assert not await dispatch.deliver_due(sessions, at=stamp)
        async with sessions() as db:
            deliveries = {row.target_kind: row for row in await db.scalars(select(Delivery))}
            assert deliveries["person"].status == "sent"
            assert deliveries["channel"].status == "failed"
            assert deliveries["channel"].outcome == "permanent"
            assert deliveries["channel"].attempts == dispatch.MAX_ATTEMPTS
        assert calls == [("C123", "Person added")] * dispatch.MAX_ATTEMPTS
        await engine.dispose()

    asyncio.run(verify())


def test_inbox_keeps_generic_notice_without_exposing_person_details(database, monkeypatch):
    from src.app.events import permissions
    from src.app.notifications import router

    with Session(database) as db:
        event = DomainEvent(event_type="person.created", entity_id=1)
        db.add(event)
        db.flush()
        delivery = Delivery(event_id=event.id, target_kind="person", target_id="1", status="sent")
        db.add(delivery)
        db.flush()
        user = db.get(User, 1)
        assert dispatch.resolve_for_recipient(db, user, event) is None
        assert dispatch.deliver_inbox(db, 1, event, delivery) == "sent"
        db.flush()
        notice = db.scalar(select(Notice))
        service = dispatch_inbox_service(db)
        assert router.audiences(db, user, service)(notice) == (None, dispatch.access_path(delivery))
        assert notice.kind == "domain_activity"
        monkeypatch.setattr(router, "grant_scopes",
                            lambda *a: {"global"} if a[-1] == "people.view" else set())
        assert dispatch.resolve_for_recipient(db, user, event) == (None, "/people/1")
        monkeypatch.setattr(router, "grant_scopes", permissions.grant_scopes)
        assert dispatch.resolve_for_recipient(db, user, event) is None
        assert router.audiences(db, user, service)(notice) == (None, dispatch.access_path(delivery))


def dispatch_inbox_service(db):
    from src.app.events.daos.eventDAO import EventDAO
    from src.app.events.services.eventService import EventService

    return EventService(EventDAO(db))


def test_whole_church_dm_addresses_only_the_selected_linked_account(database, monkeypatch):
    from src.app.domain_events import router
    from src.app.slack import put as put_slack
    from src.app.sermons.models import Sermon

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "visible_to_recipient", lambda db, uid, event: event.entity_id != 9)
    monkeypatch.delenv("FLOCKI_SLACK_WEB_ORIGIN", raising=False)
    calls = []

    async def send(config, member, **options):
        calls.append((member, options))

    monkeypatch.setattr(slack_transport, "send_notice", send)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            put_slack(db, "config", dict(install="one", enabled=True, token="mock-token"))
            put_slack(db, "link:1", dict(install="one", verified=True, uid=1, member="USELECTED"))
            put_slack(db, "link:2", dict(install="one", verified=True, uid=2, member="UOTHER"))
            db.add(Sermon(id=9, title="Grace and truth", passage="John 1:14", preacher_id=1,
                          manuscript="SECRET MANUSCRIPT"))
            db.add_all([Rule(event_type=key, target_kind="slack_dm", target_id="1", enabled=True)
                        for key in ("person.created", "sermon.created")])
            db.flush()
            publish(db, "person.created", entity_id=1)
            publish(db, "person.created", entity_id=9)
            publish(db, "sermon.created", entity_id=9)
            db.commit()
        for _ in range(3):
            async with sessions.begin() as db:
                assert await dispatch.fan_out_one(db)
        for _ in range(3):
            assert await dispatch.deliver_due(sessions)
        assert not await dispatch.deliver_due(sessions)
        async with sessions() as db:
            rows = list(await db.scalars(select(Delivery).order_by(Delivery.id)))
            assert [d.status for d in rows] == ["sent", "sent", "sent"]
            assert all(row.access_key for row in rows)
            assert rows[0].access_key != rows[1].access_key
            first_key, second_key, third_key = [r.access_key for r in rows]
        origin = "https://citychurch.flocki.cloud/notifications/activity/"
        assert calls == [
            ("USELECTED", {"label": "Person added\nPerson: Test", "direct_message": True, "open_link": origin + first_key}),
            ("USELECTED", {"label": "You have a new notification", "direct_message": True, "open_link": origin + second_key}),
            ("USELECTED", {"label": "Sermon created\nTitle: Grace and truth\nPassage: John 1:14\nPreacher: Test",
                           "direct_message": True, "open_link": origin + third_key}),
        ]
        await engine.dispose()

    asyncio.run(verify())


def test_overlapping_group_fanout_is_paged_deduplicated_and_rechecked(database, monkeypatch):
    from src.app.domain_events import router

    members = {"7": [1, 2, 3], "8": [2, 4], "9": [1, 2, 3], "10": [2, 4]}
    cursors = []
    delivered = []

    def eligible(db, rule, *, after, limit):
        cursors.append((rule.target_kind, after, limit))
        return [u for u in members[rule.target_id] if u > after][:limit]

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(router, "recipient_user_ids", eligible)
    monkeypatch.setattr(router, "rule_contains_user", lambda db, rule, uid: uid in members[rule.target_id])
    monkeypatch.setattr(router, "dm_targets", lambda db, people: [p for p in people if p["id"] in ("2", "4")])
    monkeypatch.setattr(dispatch, "RULE_BATCH", 2)
    monkeypatch.setattr(dispatch, "deliver_inbox",
                        lambda db, uid, event, delivery: delivered.append(("inbox", uid)) or "sent")
    monkeypatch.setattr(dispatch, "slack_dm_destination", lambda db, uid, event: ({}, f"UUSER{uid}"))

    async def send(config, user, **options):
        assert options["direct_message"]
        delivered.append(("dm", int(user.removeprefix("UUSER"))))

    monkeypatch.setattr(slack_transport, "send_notice", send)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add_all([Rule(event_type="person.created", enabled=True, target_kind=kind, target_id=str(i))
                        for i, kind in enumerate(["group", "group", "slack_dm_group", "slack_dm_group"], 7)])
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        for _ in range(10):
            async with sessions.begin() as db:
                if not await dispatch.fan_out_one(db):
                    break
        # User 3 leaves the group after fan-out; they shouldn't receive this older job.
        members["7"].remove(3)
        for _ in range(10):
            if not await dispatch.deliver_due(sessions):
                break
        assert ("group", 2, 2) in cursors
        assert ("slack_dm_group", 2, 2) in cursors
        assert sorted(delivered) == [("dm", 2), ("dm", 4), ("inbox", 1), ("inbox", 2), ("inbox", 4)]
        await engine.dispose()

    asyncio.run(verify())


def test_group_and_any_activity_filters_ignore_obsolete_role_filters(database):
    change = "people_flow.task_assigned"

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add_all([
                Rule(event_type=change, target_kind="person", target_id="1"),
                Rule(event_type=change, scope_id=7, target_kind="person", target_id="2"),
                Rule(event_type=change, scope_role_id=7, target_kind="person", target_id="3"),
            ])
            db.flush()
            publish(db, change, entity_id=1)
            publish(db, change, entity_id=2, scope_id=7)
            publish(db, change, entity_id=3)
            db.commit()
        for _ in range(3):
            async with sessions.begin() as db:
                assert await dispatch.fan_out_one(db)
        async with sessions() as db:
            rows = await db.execute(select(DomainEvent.entity_id, Delivery.target_id)
                                    .join(Delivery, Delivery.event_id == DomainEvent.id))
            assert set(rows) == {(1, "1"), (2, "1"), (2, "2"), (3, "1")}
        await engine.dispose()

    asyncio.run(verify())


def test_filter_migration_does_not_broaden_existing_service_rules(database):
    from sqlalchemy import text
    from src.app.schema_updates import apply_schema_updates

    apply_schema_updates(database)
    with Session(database) as db:
        db.add_all([
            Rule(event_type="service_plan.finalized", scope_id=2, target_kind="person", target_id="1"),
            Rule(event_type="service_plan.finalized", target_kind="person", target_id="1"),
            Rule(event_type="calendar.event_created", scope_id=2, target_kind="person", target_id="1"),
        ])
        db.execute(text("DELETE FROM schema_migrations WHERE version = :revision"),
                   {"revision": "034_notification_activity_filters"})
        db.commit()
    apply_schema_updates(database)
    apply_schema_updates(database)
    with Session(database) as db:
        rows = list(db.scalars(select(Rule).order_by(Rule.id)))
        assert [(r.scope_id, r.enabled) for r in rows] == [(2, False), (None, True), (2, True)]


def test_held_lease_blocks_a_second_claim_until_expiry(database, monkeypatch):
    from src.app.domain_events import outbox, router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({"enabled": True}, None))

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add(Rule(event_type="person.created", target_kind="channel", target_id="C123", enabled=True))
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            assert await dispatch.fan_out_one(db)
        stamp = now()
        async with sessions.begin() as db:
            claimed = await dispatch.claim_delivery(db, at=stamp)
            assert claimed and claimed["send"]
            token = claimed["token"]
        async with sessions.begin() as db:
            assert await dispatch.claim_delivery(db, at=stamp + timedelta(seconds=1)) is None
        later = stamp + timedelta(seconds=outbox.LEASE_SECONDS + 1)
        async with sessions.begin() as db:
            assert await dispatch.recover_expired_deliveries(db, at=later) == 1
            fresh = await dispatch.claim_delivery(db, at=later)
            assert fresh and fresh["token"] != token
            assert not await dispatch.complete_delivery(db, claimed, at=later, provider_message_id="stale")
            row = await db.get(Delivery, claimed["id"])
            assert row.status == "pending" and row.claim_token == fresh["token"]
        await engine.dispose()

    asyncio.run(verify())


def test_flow_transition_shares_delivery_keys_across_step_and_general_rules(database):
    from src.app.domain_events.flow_rules import ENTER, COMPLETE

    with Session(database) as db:
        db.add_all([
            Rule(event_type="people_flow.task_advanced", target_kind="person", target_id="1"),
            Rule(event_type=ENTER, step_id=8, target_kind="person", target_id="1"),
            Rule(event_type=COMPLETE, step_id=7, target_kind="email", target_id="1"),
            Rule(event_type=ENTER, step_id=7, target_kind="slack_dm", target_id="1"),
        ])
        db.flush()
        event = publish(db, "people_flow.task_advanced", entity_id=42)
        event.entered_step_id, event.completed_step_id = 8, 7
        db.flush()
        # The restricted inbox receipt was delivered during the flow transaction.
        db.add(Delivery(event_id=event.id, target_kind="person", target_id="1", status="sent"))
        db.commit()

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        async with sessions.begin() as db:
            assert await dispatch.fan_out_one(db)
        async with sessions() as db:
            rows = await db.execute(select(Delivery.target_kind, Delivery.status).order_by(Delivery.id))
            assert rows.all() == [("person", "sent"), ("email", "pending")]
        await engine.dispose()

    asyncio.run(verify())


def test_crash_between_fanout_pages_resumes_without_duplicates(database, monkeypatch):
    from src.app.domain_events import router

    members = [1, 2, 3, 4, 5]

    def eligible(db, rule, *, after, limit):
        return [u for u in members if u > after][:limit]

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(router, "recipient_user_ids", eligible)
    monkeypatch.setattr(dispatch, "RULE_BATCH", 2)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add(Rule(event_type="person.created", target_kind="group", target_id="7", enabled=True))
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            assert await dispatch.fan_out_one(db)
        async with sessions() as db:
            event = await db.scalar(select(DomainEvent))
            rows = list(await db.scalars(select(Delivery).order_by(Delivery.target_id)))
            assert event.dispatched_at is None
            assert [row.target_id for row in rows] == ["1", "2"]
            assert await dispatch.claim_delivery(db) is None
        # Crash after the first page. Resume from the stored cursor.
        for _ in range(6):
            async with sessions.begin() as db:
                if not await dispatch.fan_out_one(db):
                    break
        async with sessions() as db:
            event = await db.scalar(select(DomainEvent))
            rows = list(await db.scalars(select(Delivery).order_by(Delivery.target_id)))
            assert event.dispatched_at is not None
            assert [row.target_id for row in rows] == ["1", "2", "3", "4", "5"]
        await engine.dispose()

    asyncio.run(verify())


def test_two_purposes_to_the_same_destination_stay_distinct(database, monkeypatch):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            db.add_all([
                Rule(event_type="person.created", target_kind="person", target_id="1", enabled=True),
                Rule(event_type="person.created", target_kind="slack_dm", target_id="1", enabled=True),
                Rule(event_type="person.created", target_kind="email", target_id="1", enabled=True),
            ])
            db.flush()
            publish(db, "person.created", entity_id=1)
            db.commit()
        async with sessions.begin() as db:
            assert await dispatch.fan_out_one(db)
        async with sessions() as db:
            rows = list(await db.scalars(select(Delivery).order_by(Delivery.target_kind)))
            assert {(row.target_kind, row.target_id) for row in rows} == {
                ("email", "1"), ("person", "1"), ("slack_dm", "1"),
            }
            purposes = {dispatch.DELIVERY_PURPOSES[row.target_kind] for row in rows}
            assert purposes == {("email", "email"), ("inbox", "inbox"), ("slack", "direct_message")}
        await engine.dispose()

    asyncio.run(verify())


def test_replay_refuses_sent_deliveries_and_revoked_destinations(database, monkeypatch):
    from src.app.domain_events import router

    monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
    monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({"enabled": True}, None))

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        stamp = now()
        with Session(database) as db:
            db.add(Rule(event_type="person.created", target_kind="channel", target_id="C123", enabled=True,
                        updated_at=stamp-timedelta(seconds=1)))
            db.flush()
            event = DomainEvent(event_type="person.created", entity_id=1, created_at=stamp, dispatched_at=stamp)
            db.add(event)
            db.flush()
            sent = Delivery(event_id=event.id, target_kind="channel", target_id="C123", status="sent")
            failed = Delivery(event_id=event.id, target_kind="channel", target_id="C999", status="failed")
            db.add_all([sent, failed])
            db.commit()
            sent_id, failed_id = sent.id, failed.id
        async with sessions.begin() as db:
            assert not await dispatch.replay_delivery(db, sent_id)
            row = await db.get(Delivery, sent_id)
            assert row.status == "sent"
        monkeypatch.setattr(dispatch, "slack_destination", lambda *_: None)
        async with sessions.begin() as db:
            assert not await dispatch.replay_delivery(db, failed_id)
            row = await db.get(Delivery, failed_id)
            assert row.status == "failed"
        monkeypatch.setattr(dispatch, "slack_destination", lambda *_: ({"enabled": True}, None))
        monkeypatch.setattr(router, "may_dispatch_rule", lambda *_: True)
        with Session(database) as db:
            db.add(Rule(event_type="person.created", target_kind="channel", target_id="C999", enabled=True,
                        updated_at=stamp-timedelta(seconds=1)))
            db.commit()
        async with sessions.begin() as db:
            assert await dispatch.replay_delivery(db, failed_id)
            row = await db.get(Delivery, failed_id)
            assert row.status == "pending"
        await engine.dispose()

    asyncio.run(verify())


def test_prune_keeps_events_and_deliveries(database):
    stamp = now() - timedelta(days=31)

    async def verify():
        engine = dispatch.make_engine(database.url)
        sessions = async_sessionmaker(engine)
        with Session(database) as db:
            event = DomainEvent(event_type="person.created", entity_id=1, created_at=stamp, dispatched_at=stamp)
            db.add(event)
            db.flush()
            delivery = Delivery(event_id=event.id, target_kind="person", target_id="1", status="sent")
            db.add(delivery)
            db.flush()
            db.add(Notice(user_id=1, section="activity", kind="domain_activity",
                          target_id=delivery.id, target_type="domain_delivery"))
            db.commit()
            event_id, delivery_id = event.id, delivery.id
        async with sessions.begin() as db:
            await dispatch.prune(db)
        async with sessions() as db:
            assert await db.get(DomainEvent, event_id) is not None
            assert await db.get(Delivery, delivery_id) is not None
            assert await db.scalar(select(Notice)) is None
        await engine.dispose()

    asyncio.run(verify())


def test_processor_limits_and_standalone_entrypoint():
    from src.app.domain_events import worker

    assert dispatch.TENANT_CONCURRENCY == 1
    assert dispatch.EXTERNAL_CONCURRENCY == 1
    assert callable(worker.run)
    assert "python -m src.app.domain_events.worker" in worker.__doc__
    assert "sleep" in worker.__doc__.lower()


def test_rich_content_permissions_and_shared_safety(database, monkeypatch):
    from src.app.domain_events import content
    from src.app.sermons.models import Sermon
    from src.app.telegram.delivery import notice_text
    from src.app.domain_events.email_templates import TemplateInput, render

    with Session(database) as db:
        db.get(Person, 1).last_name = "Preacher"
        db.add(Sermon(id=1, title="Grace <and> truth", passage="John 1:14", preacher_id=1,
                      manuscript="PRIVATE MANUSCRIPT", outline="PRIVATE OUTLINE", service_notes="PRIVATE NOTES"))
        db.flush()
        event = DomainEvent(event_type="sermon.created", entity_id=1)
        body = content.message(db, event, "Sermon created", shared=True)
        assert "Title: Grace <and> truth" in body
        assert "Passage: John 1:14" in body
        assert "Preacher: Test Preacher" in body
        assert "PRIVATE" not in body
        rendered = notice_text(label="Sermon created", open_link="https://example.test/activity",
                               shared=True, event_type=event.event_type, body=body)
        assert "Grace &lt;and&gt; truth" in rendered and "John 1:14" in rendered
        assert "Open in Flocki" in rendered
        assert not dispatch.visible_to_recipient(db, 1, event)
        assert content.message(db, event, "Sermon created", user_id=1) == body
        person = DomainEvent(event_type="person.created", entity_id=1)
        assert content.message(db, person, "Person added", user_id=1) == content.GENERIC
        monkeypatch.setattr(dispatch, "visible_to_recipient", lambda *_: True)
        assert content.message(db, event, "Sermon created", user_id=1) == body
        template = TemplateInput(name="Notice", subject="Sermon created", heading="New sermon", body="Hello!")
        email = render(template, {}, "test@example.org", "https://example.test", activity_details=content.details(db, event))
        assert "John 1:14" in email.text and "Grace &lt;and&gt; truth" in email.html
        assert "PRIVATE" not in email.text
        person = DomainEvent(event_type="person.created", entity_id=1)
        assert content.message(db, person, "Person added", shared=True) == content.GENERIC
        assert "Test Preacher" in content.message(db, person, "Person added", user_id=1)


def test_telegram_rich_message_preserves_link_and_escaping():
    from src.app.telegram.delivery import notice_text

    body = "Sermon created\n" + "\n".join(["<" * 300] * 9)
    text = notice_text(label="Sermon created", shared=True, event_type="sermon.created",
                       open_link="https://example.test/receipt", body=body)
    assert len(text) <= 4096
    assert "<a href=\"https://example.test/receipt\">Open in Flocki</a>" in text
    assert "More details" in text and "&lt;" in text


def test_all_personal_activity_types_have_meaningful_content(database, monkeypatch):
    from datetime import date, time
    from src.app.domain_events import content
    from src.app.events.models.database.models import EventType, EventSeries
    from src.app.people_flows.models import Flow, Step, Run
    from src.app.departments.models.database.models import Department
    from src.app.ministry_tasks.models import TaskCard, TaskColumn

    monkeypatch.setattr(dispatch, "visible_to_recipient", lambda *_: True)
    with Session(database) as db:
        db.add_all([
            EventType(id=1, name="Meeting"),
            Department(id=1, name="Hospitality"),
            Flow(id=1, name="Welcome process", description="", options={}, creator=1, state="published"),
        ])
        db.flush()
        db.add_all([
            EventSeries(id=1, event_type_id=1, title="Team meeting", description="Discuss plans",
                        start_date=date(2026, 12, 27), start_time=time(9), end_time=time(10)),
            Step(id=1, flow=1, position=1, name="Welcome", instructions="Call the visitor", actions=[]),
            Step(id=2, flow=1, position=2, name="Follow up", instructions="Arrange visit", actions=[]),
            TaskColumn(id=1, ministry_id=1, name="To do", position=1),
        ])
        db.flush()
        db.add_all([
            Run(id=1, flow=1, person=1, step=2, credits=[], deadline=date(2026, 12, 28)),
            TaskCard(id=1, ministry_id=1, column_id=1, title="Prepare welcome packs",
                     description="Bring 10 packs", assignee_person_id=1, created_by=1),
        ])
        db.flush()
        for key in [key for key in CATALOG if key.startswith("people_flow.")]:
            event = DomainEvent(event_type=key, entity_id=1, completed_step_id=1, entered_step_id=2)
            result = content.details(db, event)
            assert all(value in result for value in ("Test", "Welcome process", "Welcome", "Follow up"))
            assert content.details(db, event, shared=True) == ""
        for key in [key for key in CATALOG if key.startswith("ministry_task.")]:
            event = DomainEvent(event_type=key, entity_id=1, entered_column_id=1)
            assert all(value in content.details(db, event) for value in ("Prepare welcome packs", "Hospitality", "To do", "Bring 10 packs"))
            assert content.details(db, event, shared=True) == ""
        event = DomainEvent(event_type="calendar.event_created", entity_id=1)
        assert "Team meeting" in content.details(db, event)
        assert "09:00–10:00" in content.details(db, event)
        assert not content.details(db, event, shared=True)
        monkeypatch.setattr(dispatch, "visible_to_recipient", lambda *_: False)
        assert content.recipient_details(db, 1, event) is None
        db.get(EventSeries, 1).website_public = True
        assert "Team meeting" in content.details(db, event, shared=True)
        assert "Discuss plans" not in content.details(db, event, shared=True)
        assert content.recipient_details(db, 1, event) == content.details(db, event, shared=True)


def test_inbox_renders_safe_sermon_summary_without_granting_current_access(database, monkeypatch):
    from src.app.notifications import router
    from src.app.sermons.models import Sermon

    with Session(database) as db:
        db.add(Sermon(id=1, title="A sermon on grace", passage="Romans 5", preacher_id=1, manuscript="SECRET"))
        event = DomainEvent(event_type="sermon.created", entity_id=1)
        db.add(event)
        db.flush()
        delivery = Delivery(event_id=event.id, target_kind="person", target_id="1", status="sent")
        db.add(delivery)
        db.flush()
        dispatch.deliver_inbox(db, 1, event, delivery)
        db.flush()
        user = db.get(User, 1)
        service = dispatch_inbox_service(db)
        result = router.inbox(before=None, limit=20, service=service, actor=user)["items"][0]
        assert result["title"] == "Sermon created"
        assert "A sermon on grace" in result["detail"] and "Romans 5" in result["detail"]
        assert "SECRET" not in result["detail"]
        assert result["path"] == dispatch.access_path(delivery)
        assert dispatch.resolve_for_recipient(db, user, event) is None
        monkeypatch.setattr(router, "grant_scopes", lambda *args: {"global"} if args[-1] == "sermons.view" else set())
        result = router.inbox(before=None, limit=20, service=service, actor=user)["items"][0]
        assert result["title"] == "Sermon created"
        assert "A sermon on grace" in result["detail"] and "Romans 5" in result["detail"]
        assert "SECRET" not in result["detail"]


def test_email_without_record_access_contains_only_safe_activity_summary(database):
    from src.app.domain_events import email_templates
    from src.app.domain_events.models import EmailTemplate
    from src.app.notifications.models import Subscription
    from src.app.sermons.models import Sermon

    with Session(database) as db:
        user = db.get(User, 1)
        user.email = "test@example.org"
        db.add(Subscription(user_id=1, section="email"))
        db.add(Sermon(id=1, title="Faith and hope", passage="Romans 5", preacher_id=1,
                      manuscript="PRIVATE MANUSCRIPT"))
        template = EmailTemplate(id=1, **email_templates.TemplateInput(
            name="Sermon notice", subject="{{sermon.title}}", heading="{{event.label}}",
            body="PRIVATE CUSTOM MESSAGE: {{sermon.title}}").model_dump())
        db.add(template)
        db.flush()
        event = DomainEvent(event_type="sermon.created", entity_id=1, created_at=now())
        rule = Rule(event_type=event.event_type, target_kind="email", target_id="1", template_id=1)
        job = Delivery(target_id="1")
        assert dispatch.resolve_for_recipient(db, user, event) is None
        result = email_templates.prepare(db, rule, event, job, "https://example.test/receipt")
        assert result.subject == "Sermon created"
        for value in ("Faith and hope", "Romans 5", "Preacher: Test"):
            assert value in result.text and value in result.html
        assert "PRIVATE" not in result.text and "PRIVATE" not in result.html
        assert "https://example.test/receipt" in result.text
        # Personal events still use the generic message without record access.
        template.subject = template.heading = template.body = "{{event.label}}"
        person = DomainEvent(event_type="person.created", entity_id=1, created_at=now())
        generic = email_templates.prepare(db, rule, person, job, "https://example.test/receipt")
        assert generic.subject == "New Flocki notification"
        assert "Person: Test" not in generic.text
