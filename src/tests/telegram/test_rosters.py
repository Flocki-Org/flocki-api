"""Telegram roster invitations and verified callback replies."""
import asyncio
from datetime import date, datetime, time
from uuid import UUID

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlalchemy.orm import Session

from src.app.database import Base
from src.app.departments.models.database.models import Department
from src.app.domain_events import dispatch
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Person
from src.app.rosters import delivery, replies
from src.app.rosters.models import DutyAssignment, DutyReply, RosterHistory
from src.app.telegram import client, processor, transport
from src.app.telegram.crypto import encrypt_token
from src.app.telegram.models import TelegramConfig, TelegramInteraction, TelegramPersonLink, TelegramUpdate
from src.app.tenancy.classification import CITYCHURCH_ID
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.users.models.database.models import User

CITY = TenantContext(UUID(CITYCHURCH_ID), "citychurch", "active")
DAY = date(2030, 1, 2)
TOKEN = "123456789:AAHxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"


@pytest.fixture
def database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'telegram-rosters.db'}")
    import_all_models()
    Base.metadata.create_all(engine)
    monkeypatch.setenv("FLOCKI_TELEGRAM_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(replies, "local_now", lambda: datetime(2030, 1, 1, 10))
    calls = []

    async def send(token, chat_id, text, **kwargs):
        calls.append({"chat_id": chat_id, "text": text, "markup": kwargs.get("reply_markup")})
        return "41"

    remote = []

    def fake(token, method, **payload):
        remote.append((method, payload))
        if method == "editMessageText" and fake.fail_edit:
            raise RuntimeError("edit failed")
        return True

    fake.fail_edit = False
    monkeypatch.setattr(transport, "send_message", send)
    monkeypatch.setattr(client, "call", fake)
    stamp = datetime(2030, 1, 1, 8)
    with Session(engine) as db:
        db.add(Department(id=42, name="Welcome", roster_enabled=True, active=True))
        db.add(Person(id=3, first_name="NoAccount"))
        db.add(TelegramConfig(integration_id=CITY.id, bot_id=11, bot_username="bot11",
                              token_encrypted=encrypt_token(TOKEN), enabled=True, status="connected",
                              config_version=1, created_at=stamp, updated_at=stamp))
        db.add(TelegramPersonLink(person_id=3, telegram_user_id=503, private_chat_id=503,
                                  state="active", notify=True, created_at=stamp, updated_at=stamp))
        db.commit()
    engine.calls = calls
    engine.remote = remote
    engine.fake = fake
    yield engine
    engine.dispose()


def _publish(engine, person_id=3):
    with Session(engine) as db:
        slot = DutyAssignment(department_id=42, person_id=person_id, duty_date=DAY,
                              start_time=time(9), label="Welcome desk")
        db.add(slot)
        db.flush()
        replies.publish_duty(db, slot)
        db.commit()
        return slot.id


def _drain(engine):
    async def run():
        async_engine = dispatch.make_engine(engine.url)
        sessions = async_sessionmaker(async_engine)
        for _ in range(8):
            if not await delivery.deliver_due(sessions):
                break
        await async_engine.dispose()

    asyncio.run(run())


def _tokens(engine):
    markup = engine.calls[-1]["markup"]["inline_keyboard"][0]
    return {button["text"]: button["callback_data"] for button in markup}


def _callback(engine, token, *, user_id=503, chat_id=503, chat_type="private", update_id=1):
    payload = {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb{update_id}",
            "data": token,
            "from": {"id": user_id, "is_bot": False},
            "message": {"message_id": 41, "chat": {"id": chat_id, "type": chat_type}},
        },
    }
    with Session(engine) as db:
        db.add(TelegramUpdate(integration_id=CITY.id, config_version=1, update_id=update_id, payload=payload, status="pending"))
        db.commit()
        processor.process_pending(db)


def test_non_user_receives_private_assignment_and_can_accept(database):
    slot_id = _publish(database)
    _drain(database)
    with Session(database) as db:
        assert db.scalar(select(User).where(User.person_id == 3)) is None
        job = db.get(DutyReply, (slot_id, 3))
        assert job.delivery == "telegram"
        assert job.provider_message_id == "41"
    text = database.calls[-1]["text"]
    assert "Welcome desk" in text
    assert "Welcome" in text
    assert "09:00" in text
    assert "Africa/Johannesburg" in text
    tokens = _tokens(database)
    assert set(tokens) == {"Accept", "Decline", "Tentative"}
    assert all(len(value.encode()) <= 64 for value in tokens.values())
    _callback(database, tokens["Accept"])
    with Session(database) as db:
        reply = db.get(DutyReply, (slot_id, 3))
        assert reply.response == "accepted"
        history = db.scalar(select(RosterHistory).where(RosterHistory.duty_id == slot_id,
                                                        RosterHistory.action == "Accepted · telegram"))
        assert history is not None
    assert any(method == "editMessageText" for method, _ in database.remote)


def test_wrong_sender_and_group_button_are_rejected(database):
    slot_id = _publish(database)
    _drain(database)
    token = _tokens(database)["Accept"]
    _callback(database, token, user_id=999, chat_id=999, update_id=2)
    _callback(database, token, chat_type="supergroup", chat_id=-100, update_id=3)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response is None


def test_stale_and_reassigned_callbacks_do_not_change_state(database):
    slot_id = _publish(database)
    _drain(database)
    token = _tokens(database)["Accept"]
    with Session(database) as db:
        slot = db.get(DutyAssignment, slot_id)
        slot.person_id = 3
        slot.revision += 1
        replies.publish_duty(db, slot)
        db.commit()
    _callback(database, token, update_id=4)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response is None
        assert db.scalar(select(TelegramInteraction).where(
            TelegramInteraction.assignment_id == slot_id, TelegramInteraction.state == "open")) is None


def test_duplicate_out_of_order_and_response_change(database):
    slot_id = _publish(database)
    _drain(database)
    tokens = _tokens(database)["Accept"], _tokens(database)["Decline"]
    accept, decline = tokens
    _callback(database, decline, update_id=5)
    _callback(database, decline, update_id=6)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response == "declined"
    _callback(database, accept, update_id=7)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response == "accepted"
    with Session(database) as db:
        slot = db.get(DutyAssignment, slot_id)
        slot.revision += 1
        db.commit()
    _callback(database, decline, update_id=8)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response == "accepted"


def test_edit_failure_keeps_saved_response(database):
    slot_id = _publish(database)
    _drain(database)
    database.fake.fail_edit = True
    _callback(database, _tokens(database)["Tentative"], update_id=9)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response == "tentative"


def test_disabled_integration_rejects_callback(database):
    slot_id = _publish(database)
    _drain(database)
    token = _tokens(database)["Accept"]
    with Session(database) as db:
        db.scalar(select(TelegramConfig)).enabled = False
        db.commit()
    _callback(database, token, update_id=10)
    with Session(database) as db:
        assert db.get(DutyReply, (slot_id, 3)).response is None


def test_unlinked_person_stays_on_existing_invitation_path(database, monkeypatch):
    from unittest.mock import AsyncMock
    from src.app.domain_events import email_transport

    mail = AsyncMock()
    monkeypatch.setattr(email_transport, "provider", lambda: mail)
    monkeypatch.setenv("FLOCKI_EMAIL_WEB_ORIGIN", "https://church.example")
    monkeypatch.setenv("FLOCKI_SECRET_KEY", "test-only-secret")
    with Session(database) as db:
        db.add(Person(id=4, first_name="Unlinked", email="unlinked@example.org"))
        db.commit()
    slot_id = _publish(database, person_id=4)
    _drain(database)
    with Session(database) as db:
        job = db.get(DutyReply, (slot_id, 4))
        assert job.delivery == "email"
        slot = db.get(DutyAssignment, slot_id)
        assert slot.state == "published"
