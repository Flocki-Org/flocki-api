from datetime import date

import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from src.app.access.models import AccountRole, Role
from src.app.access.service import bootstrap_superadmin
from src.app.database import Base
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.events import CreateEvent, EventTypeInput, PlanInput, UpdateOccurrence
from src.app.events.services.eventService import EventService
from src.app.model_registry import import_all_models
from src.app.notifications.models import Notice
from src.app.notifications.router import inbox, read_all, read_one, set_watch, toggle_subscription
from src.app.notifications.service import install
from src.app.users.models.database.models import User


@pytest.fixture
def ctx():
    import_all_models()
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine, autoflush=False)
    install(session)
    with session() as db:
        admin = User(email="admin@flocki.org", first_name="Admin", password="test")
        leader = User(email="leader@example.org", first_name="Leader")
        db.add_all([admin, leader])
        db.flush()
        bootstrap_superadmin(db)
        role = db.scalar(select(Role).where(Role.key == "service-leader"))
        db.add(AccountRole(user_id=leader.id, role_id=role.id))
        db.commit()
        service = EventService(EventDAO(db))
        service_type = service.create_type(EventTypeInput(name="Sunday", has_order_of_service=True))
        yield db, admin, leader, service, service_type.id


def current(service, leader):
    return inbox(before=None, limit=20, service=service, actor=leader)


def test_watch_uses_last_published_plan_and_follows_move(ctx):
    db, admin, leader, service, type_id = ctx
    day = date(2030, 1, 6)
    assert toggle_subscription("services", True, db, leader)["subscribed"]
    assert toggle_subscription("services", True, db, leader)["subscribed"]
    with pytest.raises(HTTPException):
        toggle_subscription("people", True, db, leader)
    db.info.update(notification_actor=admin.id, notification_endpoint="create_event")
    series = service.create(CreateEvent(event_type_id=type_id, title="Sunday service", start_date=day), admin.id)
    assert current(service, admin)["unread_count"] == 0
    assert current(service, leader)["unread_count"] == 1
    set_watch(series.id, day, True, service, leader)
    read_one(current(service, leader)["items"][0]["id"], service, admin)
    assert current(service, leader)["unread_count"] == 1

    def save(status, title):
        service.save_plan(series.id, day, PlanInput(status=status, items=[{"item_type": "custom", "title": title}]), admin, authorize=True)

    save("draft", "Welcome")
    assert current(service, leader)["unread_count"] == 1
    save("final", "Welcome")
    save("draft", "Temporary edit")
    save("final", "Welcome")
    assert current(service, leader)["unread_count"] == 2
    save("final", "Call to worship")
    moved = date(2030, 1, 13)
    service.update_occurrence(series.id, day, UpdateOccurrence(date=moved, scope="this"))
    service.cancel_occurrence(series.id, moved)
    service.cancel_occurrence(series.id, moved)
    titles = [row["title"] for row in current(service, leader)["items"]]
    assert titles == ["Cancelled", "Schedule changed", "Final service plan updated", "Service plan marked final", "New service"]
    assert all(row["path"].endswith(str(moved)) for row in current(service, leader)["items"])
    read_all(service, leader)
    assert current(service, leader)["unread_count"] == 0
    grant = db.scalars(select(AccountRole).where(AccountRole.user_id == leader.id)).one()
    db.delete(grant)
    db.commit()
    assert current(service, leader)["items"] == []
    with pytest.raises(HTTPException):
        set_watch(series.id, moved, True, service, leader)


def test_creation_listener_fan_out_rolls_back_with_the_write(ctx):
    from src.app.worship.models.database.models import Song

    db, admin, leader, _, _ = ctx
    toggle_subscription("worship", True, db, leader)
    db.info.update(notification_actor=admin.id, notification_endpoint="create_song")
    db.add(Song(id=501, name="Grace", code="G1"))
    db.flush()
    assert len(list(db.scalars(select(Notice)))) == 1
    db.rollback()
    assert list(db.scalars(select(Notice))) == []
