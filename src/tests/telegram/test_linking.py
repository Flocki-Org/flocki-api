"""Person linking, group mapping and pending Telegram update processing."""
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from src.app.database import Base
from src.app.groups.models.database.models import Group
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.rosters.models import DutyAssignment
from src.app.slack import State
from src.app.telegram import client, linking, mapping, processor, service
from src.app.telegram.crypto import hash_secret
from src.app.telegram.models import (
    TelegramChallenge,
    TelegramGroupMap,
    TelegramInteraction,
    TelegramPersonLink,
    TelegramUpdate,
)
from src.app.tenancy.classification import CITYCHURCH_ID, MIDRAND_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.models import Tenant

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
OTHER = TenantContext(UUID(MIDRAND_ID), "midrandchapel", "active")
TOKEN = "123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
OTHER_TOKEN = "987654321:AAHyyyyyyyyyyyyyyyyyyyyyyyyyyyyyyy"
ACTOR = SimpleNamespace(id=1, person_id=99, enabled=True)


@pytest.fixture
def db(monkeypatch):
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TELEGRAM_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("FLOCKI_DEV_API_ORIGIN", "https://flocki.test")
    calls = []

    def fake(token, method, **payload):
        calls.append((method, payload, token))
        if method == "getMe":
            bot_id = 11 if token == TOKEN else 22
            return {"id": bot_id, "is_bot": True, "username": f"bot{bot_id}", "first_name": "Church"}
        if method == "getWebhookInfo":
            return {"url": fake.webhooks.get(token, "")}
        if method == "setWebhook":
            fake.webhooks[token] = payload["url"]
            fake.secrets[token] = payload["secret_token"]
            fake.webhook = payload["url"]
            fake.secret = payload["secret_token"]
            return True
        if method == "deleteWebhook":
            fake.webhooks[token] = ""
            fake.webhook = ""
            return True
        if method == "sendMessage":
            fake.messages.append(payload)
            return {"message_id": len(fake.messages)}
        if method == "getChatMember":
            user_id = payload["user_id"]
            if user_id == fake.bot_id:
                return {"status": fake.bot_status, "can_send_messages": fake.bot_can_post, "user": {"id": user_id}}
            return {"status": fake.members.get(user_id, "member"), "user": {"id": user_id}}
        raise AssertionError(method)

    fake.webhook = ""
    fake.secret = ""
    fake.webhooks = {}
    fake.secrets = {}
    fake.bot_id = 11
    fake.bot_status = "administrator"
    fake.bot_can_post = True
    fake.members = {}
    fake.messages = []
    monkeypatch.setattr(client, "call", fake)
    with Session(engine) as session:
        session.add_all([
            Tenant(id=CITY.id, slug=CITY.slug, status="active"),
            Tenant(id=OTHER.id, slug=OTHER.slug, status="active"),
        ])
        session.commit()
        session.calls = calls
        session.fake = fake
        session.engine = engine
        yield session
    engine.dispose()


def _enable(db, tenant=CITY, token=TOKEN, bot_id=11):
    db.fake.bot_id = bot_id
    db.expire_all()
    with tenant_context(tenant):
        service.connect(db, ACTOR, token)
        service.set_enabled(db, ACTOR, True)
        person = Person(first_name="Ada", last_name="Lovelace")
        other = Person(first_name="Alan", last_name="Turing")
        group = Group(name="Band")
        db.add_all([person, other, group])
        db.commit()
        db.refresh(person)
        db.refresh(other)
        db.refresh(group)
        return person, other, group


def _token_from_invite(result):
    return result["deep_link"].split("start=", 1)[1]


def _private(update_id, user_id, text, username="ada"):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "text": text,
            "chat": {"id": user_id, "type": "private"},
            "from": {"id": user_id, "is_bot": False, "username": username},
        },
    }


def _group(update_id, chat_id, user_id, text, chat_type="supergroup", title="Band chat"):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id,
            "text": text,
            "chat": {"id": chat_id, "type": chat_type, "title": title},
            "from": {"id": user_id, "is_bot": False, "username": "admin"},
        },
    }


def _store(db, payload, tenant=CITY):
    with tenant_context(tenant):
        config = service._config(db)
        token = TOKEN if tenant is CITY else OTHER_TOKEN
        found = {
            "id": config.integration_id,
            "tenant": tenant,
            "secret_hash": hash_secret(db.fake.secrets.get(token, db.fake.secret)),
            "enabled": True,
            "config_version": config.config_version,
            "bot_id": config.bot_id,
        }
        secret = db.fake.secrets.get(token, db.fake.secret)
        return service.accept_update(found, secret, payload, db)


def _process(db, tenant=CITY):
    with tenant_context(tenant):
        return processor.process_pending(db)


def test_invite_stores_only_token_hash(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        invited = linking.invite(db, ACTOR, person.id)
        token = _token_from_invite(invited)
        challenge = db.scalar(select(TelegramChallenge))
        assert token not in (challenge.token_hash or "")
        assert challenge.token_hash == hash_secret(token)
        assert invited["deep_link"].startswith("https://t.me/bot11?start=")
        assert linking.status(db, person.id)["linked"] is False


def test_start_requires_approval_before_private_data(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        reply = linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}")["message"])
        db.commit()
        assert "approve" in reply.lower() or "confirm" in reply.lower()
        link = db.scalar(select(TelegramPersonLink))
        assert link.state == "pending"
        assert link.telegram_user_id == 501
        assert link.private_chat_id == 501
        pending = linking.handle_private_message(db, service._config(db), _private(2, 501, "/assignments")["message"])
        assert "approve" in pending.lower()
        approved = linking.approve(db, ACTOR, person.id)
        assert approved["linked"] is True
        assert approved["approval_method"] == "admin"


def test_slack_link_does_not_prove_telegram_identity(db):
    person, other, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}")["message"])
        db.commit()
        confirmed = linking.confirm(db, SimpleNamespace(id=7, person_id=person.id), person.id)
        assert confirmed["approval_method"] == "self"
        db.add(State(tenant_id=CITY.id, key=f"person-link:{other.id}", data={"verified": True}))
        db.commit()
        token = _token_from_invite(linking.invite(db, ACTOR, other.id))
        reply = linking.handle_private_message(db, service._config(db), _private(2, 777, f"/start {token}")["message"])
        db.commit()
        assert "approve" in reply.lower()
        assert linking.status(db, other.id)["state"] == "pending"
        assert linking.status(db, other.id)["approval_method"] is None


def test_token_expiry_replay_and_wrong_bot(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        challenge = db.scalar(select(TelegramChallenge))
        challenge.expires_at = service._now() - timedelta(minutes=1)
        db.commit()
        expired = linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}")["message"])
        db.commit()
        assert "expired" in expired.lower()
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        first = linking.handle_private_message(db, service._config(db), _private(2, 501, f"/start {token}")["message"])
        db.commit()
        replay = linking.handle_private_message(db, service._config(db), _private(3, 501, f"/start {token}")["message"])
        db.commit()
        assert "already used" in replay.lower()
        assert "approve" in first.lower() or "confirm" in first.lower()
        linking.revoke_link(db, ACTOR, person.id)
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        config = service._config(db)
        config.bot_id = 99
        db.commit()
        wrong = linking.handle_private_message(db, config, _private(4, 501, f"/start {token}")["message"])
        db.commit()
        assert "different bot" in wrong.lower()


def test_identity_collision_and_no_silent_overwrite(db):
    person, other, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}", username="same")["message"])
        db.commit()
        linking.approve(db, ACTOR, person.id)
        with pytest.raises(HTTPException) as blocked:
            linking.invite(db, ACTOR, person.id)
        assert blocked.value.status_code == 409
        other_token = _token_from_invite(linking.invite(db, ACTOR, other.id))
        collision = linking.handle_private_message(
            db, service._config(db), _private(2, 501, f"/start {other_token}", username="same")["message"]
        )
        db.commit()
        assert "already linked" in collision.lower()
        assert linking.status(db, other.id)["state"] == "unlinked"
        unused = db.scalar(select(TelegramChallenge).where(TelegramChallenge.person_id == other.id))
        assert unused.consumed_at is None


def test_username_is_never_used_for_authentication(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}", username="shared")["message"])
        db.commit()
        linking.approve(db, ACTOR, person.id)
        stranger = linking.handle_private_message(
            db, service._config(db), _private(2, 999, "/status", username="shared")["message"]
        )
        assert "not linked" in stranger.lower()
        own = linking.handle_private_message(db, service._config(db), _private(3, 501, "/status", username="changed")["message"])
        assert "linked" in own.lower()


def test_opt_out_unlink_and_revocation_invalidate_actions(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}")["message"])
        db.commit()
        linking.approve(db, ACTOR, person.id)
        db.add(TelegramInteraction(token_hash="abc", person_id=person.id, state="open", created_at=service._now(),
                                   updated_at=service._now()))
        db.add(DutyAssignment(department_id=1, duty_date=service._now().date(), label="Keys", person_id=person.id,
                              state="published"))
        db.commit()
        assignments = linking.handle_private_message(db, service._config(db), _private(2, 501, "/assignments")["message"])
        assert "Keys" in assignments
        stopped = linking.handle_private_message(db, service._config(db), _private(3, 501, "/stop")["message"])
        db.commit()
        assert "stopped" in stopped.lower()
        hidden = linking.handle_private_message(db, service._config(db), _private(4, 501, "/assignments")["message"])
        assert "approve" in hidden.lower() or "stopped" in hidden.lower()
        assert db.scalar(select(TelegramInteraction)).state == "revoked"
        linking.revoke_link(db, ACTOR, person.id)
        assert linking.status(db, person.id)["state"] == "unlinked"
        after = linking.handle_private_message(db, service._config(db), _private(5, 501, "/status")["message"])
        assert "not linked" in after.lower()


def test_disable_and_disconnect_invalidate_outstanding(db):
    person, _, group = _enable(db)
    with tenant_context(CITY):
        linking.invite(db, ACTOR, person.id)
        mapping.challenge(db, ACTOR, group.id)
        db.add(TelegramInteraction(token_hash="open", person_id=person.id, state="open", created_at=service._now(),
                                   updated_at=service._now()))
        db.commit()
        service.set_enabled(db, ACTOR, False)
        challenges = list(db.scalars(select(TelegramChallenge)))
        assert challenges and all(row.revoked_at is not None for row in challenges)
        assert db.scalar(select(TelegramInteraction)).state == "revoked"
        service.set_enabled(db, ACTOR, True)
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}")["message"])
        db.commit()
        service.disconnect(db, ACTOR)
        assert db.scalar(select(TelegramPersonLink)).state == "revoked"


def test_webhook_ack_is_separate_from_processing(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
    accepted = _store(db, _private(11, 501, f"/start {token}"))
    assert accepted == {"ok": True, "duplicate": False}
    with tenant_context(CITY):
        row = db.scalar(select(TelegramUpdate))
        assert row.status == "pending"
        assert db.scalar(select(TelegramPersonLink)) is None
    assert _process(db) == 1
    with tenant_context(CITY):
        assert db.scalar(select(TelegramUpdate)).status == "processed"
        assert db.scalar(select(TelegramPersonLink)).state == "pending"
        assert db.fake.messages[-1]["chat_id"] == 501


def test_ordinary_group_chat_and_channels_are_not_ingested(db):
    _, _, group = _enable(db)
    with tenant_context(CITY):
        mapping.challenge(db, ACTOR, group.id)
    _store(db, _group(21, -100, 8, "hello everyone"))
    _store(db, {
        "update_id": 22,
        "message": {
            "text": "/map unused",
            "chat": {"id": -200, "type": "channel", "title": "News"},
            "from": {"id": 8, "is_bot": False},
        },
    })
    _process(db)
    with tenant_context(CITY):
        assert db.scalar(select(TelegramGroupMap)) is None
        texts = [item.get("text") for item in db.fake.messages]
        assert "hello everyone" not in texts
        assert all("message" not in row.payload for row in db.scalars(select(TelegramUpdate)))


def test_mapping_requires_admin_and_rejects_replay(db):
    _, _, group = _enable(db)
    db.fake.members[8] = "administrator"
    db.fake.members[9] = "member"
    with tenant_context(CITY):
        command = mapping.challenge(db, ACTOR, group.id)["command"]
        token = command.split(" ", 1)[1]
    _store(db, _group(31, -100, 9, f"/map {token}"))
    _process(db)
    with tenant_context(CITY):
        assert db.scalar(select(TelegramGroupMap)) is None
        unused = db.scalar(select(TelegramChallenge).where(TelegramChallenge.purpose == "map"))
        assert unused.consumed_at is None
    _store(db, _group(32, -100, 8, f"/map@bot11 {token}"))
    _process(db)
    with tenant_context(CITY):
        mapped = db.scalar(select(TelegramGroupMap))
        assert mapped is not None
        assert mapped.chat_id == -100
        assert mapped.state == "active"
    _store(db, _group(33, -101, 8, f"/map {token}"))
    _process(db)
    with tenant_context(CITY):
        assert db.scalar(select(TelegramGroupMap).where(TelegramGroupMap.chat_id == -101)) is None
        replies = [item["text"] for item in db.fake.messages]
        assert any("already used" in text.lower() or "not valid" in text.lower() for text in replies)


def test_removed_bot_marks_mapping_removed(db):
    _, _, group = _enable(db)
    db.fake.members[8] = "creator"
    with tenant_context(CITY):
        token = mapping.challenge(db, ACTOR, group.id)["command"].split(" ", 1)[1]
    _store(db, _group(41, -100, 8, f"/map {token}", chat_type="group"))
    _process(db)
    _store(db, {
        "update_id": 42,
        "my_chat_member": {
            "chat": {"id": -100, "type": "group", "title": "Band chat"},
            "new_chat_member": {"status": "kicked", "user": {"id": 11, "is_bot": True}},
        },
    })
    _process(db)
    with tenant_context(CITY):
        assert db.scalar(select(TelegramGroupMap)).state == "removed"
        revoked = mapping.revoke_map(db, ACTOR, db.scalar(select(TelegramGroupMap)).id)
        assert revoked["state"] == "revoked"


def test_private_block_marks_link_blocked(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {token}")["message"])
        db.commit()
        linking.approve(db, ACTOR, person.id)
    _store(db, {
        "update_id": 51,
        "my_chat_member": {
            "chat": {"id": 501, "type": "private"},
            "new_chat_member": {"status": "kicked", "user": {"id": 11, "is_bot": True}},
        },
    })
    _process(db)
    with tenant_context(CITY):
        assert db.scalar(select(TelegramPersonLink)).state == "blocked"


def test_two_tenants_can_share_a_telegram_user_without_leaking(db):
    city_person, _, city_group = _enable(db, CITY, TOKEN, 11)
    city_person_id, city_group_id = city_person.id, city_group.id
    other_person, _, other_group = _enable(db, OTHER, OTHER_TOKEN, 22)
    other_person_id, other_group_id = other_person.id, other_group.id
    db.expire_all()
    with tenant_context(CITY):
        city_token = _token_from_invite(linking.invite(db, ACTOR, city_person_id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {city_token}")["message"])
        db.commit()
        linking.approve(db, ACTOR, city_person_id)
        city_map = mapping.challenge(db, ACTOR, city_group_id)
    db.expire_all()
    with tenant_context(OTHER):
        other_token = _token_from_invite(linking.invite(db, ACTOR, other_person_id))
        linking.handle_private_message(db, service._config(db), _private(1, 501, f"/start {other_token}")["message"])
        db.commit()
        linking.approve(db, ACTOR, other_person_id)
        assert linking.status(db, other_person_id)["telegram_user_id"] == 501
        stolen = linking.handle_private_message(
            db, service._config(db), _private(2, 888, f"/start {city_token}")["message"]
        )
        db.commit()
        assert "not valid" in stolen.lower() or "different bot" in stolen.lower()
        leaked = db.scalar(select(TelegramPersonLink).where(
            TelegramPersonLink.telegram_user_id == 501,
            TelegramPersonLink.bot_id == 11,
        ))
        assert leaked is None
        other_challenge = mapping.challenge(db, ACTOR, other_group_id)
        assert city_map["command"] != other_challenge["command"]
    db.expire_all()
    with tenant_context(CITY):
        assert linking.status(db, city_person_id)["linked"] is True
        assert db.scalar(select(TelegramChallenge).where(TelegramChallenge.purpose == "map")).group_id == city_group_id


def test_help_and_status_do_not_search_people(db):
    _enable(db)
    with tenant_context(CITY):
        help_text = linking.handle_private_message(db, service._config(db), _private(1, 501, "/help")["message"])
        search = linking.handle_private_message(db, service._config(db), _private(2, 501, "find Ada Lovelace")["message"])
        db.commit()
        assert "/assignments" in help_text
        assert search is None


def test_remap_replaces_previous_channel(db):
    _, _, group = _enable(db)
    db.fake.members[8] = "administrator"
    with tenant_context(CITY):
        first = mapping.challenge(db, ACTOR, group.id)["command"]
    _store(db, _group(91, -100, 8, first))
    _process(db)
    with tenant_context(CITY):
        second = mapping.challenge(db, ACTOR, group.id)["command"]
    _store(db, _group(92, -200, 8, second))
    _process(db)
    with tenant_context(CITY):
        rows = list(db.scalars(select(TelegramGroupMap).order_by(TelegramGroupMap.id)))
        assert [(r.chat_id, r.state) for r in rows] == [(-100, "revoked"), (-200, "active")]


def test_old_config_update_never_executes_after_rotation(db):
    person, _, _ = _enable(db)
    with tenant_context(CITY):
        token = _token_from_invite(linking.invite(db, ACTOR, person.id))
    _store(db, _private(94, 501, f"/start {token}"))
    with tenant_context(CITY):
        service.connect(db, ACTOR, TOKEN, rotate=True)
    _process(db)
    with tenant_context(CITY):
        row = db.scalar(select(TelegramUpdate))
        assert row.status == "ignored" and row.payload == {}
        assert linking.status(db, person.id)["state"] == "unlinked"
