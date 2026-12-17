from uuid import uuid4
import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from src.app.database import Base
from src.app.access.models import Role, PersonRole
from src.app.notifications.models import Notice
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User
from src.app.people_flows import router as api
from src.app.people_flows.schemas import Definition, Enrol, Move
from src.app.people_flows.service import resolve_entry


@pytest.fixture
def sample():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        db.add_all([Person(id=i, first_name=str(i)) for i in range(1, 4)])
        db.flush()
        db.add_all([User(id=i, person_id=i) for i in (1, 2)])
        db.add_all([Role(id=1, key="superadmin", name="Admin", name_key="admin"),
                    Group(id=1, name="Welcome"), GroupMembership(group_id=1, person_id=2)])
        db.flush()
        db.add_all([PersonRole(person_id=i, role_id=1) for i in (1, 2)])
        db.commit()
        actor = db.get(User, 1)
        data = Definition(name="Classes", steps=[
            dict(name=f"Class {i}", actions=[] if i == 3 else [dict(targets=["user:2", "group:1", "role:1"])])
            for i in range(1, 5)])
        f = api.edit(data, None, db, actor)
        f = api.lifecycle(f["id"], "publish", 1, db, actor)
        yield db, actor, f


def test_four_classes(sample):
    db, a, f = sample
    cmd = Enrol(person=3, revision=2, command=uuid4())
    first = api.enrol(f["id"], cmd, db, a)
    assert api.enrol(f["id"], cmd, db, a) == first
    assert db.query(Notice).one().user_id == 2
    rid = first["card"]["id"]
    for version in range(1, 5):
        view = api.board(f["id"], "", None, 0, db, a)
        assert len(view["columns"]) == 4
        assert view["columns"][version-1]["count"] == 1
        move = Move(command=uuid4(), revision=2, version=version, operation="advance" if version < 4 else "complete")
        result = api.move(rid, move, db, a)
        assert result == api.move(rid, move, db, a)
        with pytest.raises(HTTPException):
            api.move(rid, move.model_copy(update={"command": uuid4()}), db, a)
    assert db.query(Notice).count() == 3
    assert len(api.history(rid, db, a)) == 5
    assert not api.profile(3, 0, db, a)["active"]
    target = db.query(Notice).first().target_id
    recipient = db.get(User, 2)
    assert resolve_entry(db, recipient, target)
    db.delete(db.get(PersonRole, (2, 1)))
    db.commit()
    assert not resolve_entry(db, recipient, target)
    with pytest.raises(HTTPException):
        api.profile(3, 0, db, recipient)


def test_correction_archive_and_repeat(sample):
    db, a, f = sample
    def start():
        return api.enrol(f["id"], Enrol(person=3, revision=2, command=uuid4()), db, a)["card"]["id"]
    rid = start()
    with pytest.raises(HTTPException):
        start()
    def move(op, version, reason=""):
        return api.move(rid, Move(command=uuid4(), revision=2, version=version, operation=op, reason=reason), db, a)
    with pytest.raises(HTTPException):
        move("complete", 1)
    move("advance", 1)
    with pytest.raises(HTTPException):
        move("correct_previous", 2)
    move("correct_previous", 2, "Wrong class")
    assert db.query(Notice).count() == 2
    move("withdraw", 3)
    assert start() != rid
    api.lifecycle(f["id"], "archive", 2, db, a)
    assert api.profile(3, 0, db, a)["active"]


def test_empty_audience_and_rollback(sample, monkeypatch):
    db, a, f = sample
    db.get(User, 2).enabled = False
    db.commit()
    cmd = Enrol(person=3, revision=2, command=uuid4())
    with monkeypatch.context() as patch:
        def fail(*args):
            raise RuntimeError("inbox unavailable")
        patch.setattr(api, "notify", fail)
        with pytest.raises(RuntimeError):
            api.enrol(f["id"], cmd, db, a)
        db.rollback()
    assert db.query(api.Run).count() == 0
    assert api.enrol(f["id"], cmd, db, a)["warning"]


def test_flexible(sample):
    db, a, f = sample
    data = Definition(name="Flexible", options={"flexible": True},
                      steps=[dict(id=s["id"], name=s["name"]) for s in f["steps"]], revision=2)
    f = api.edit(data, f["id"], db, a)
    run = api.enrol(f["id"], Enrol(person=3, revision=3, command=uuid4()), db, a)["card"]
    third = f["steps"][2]["id"]
    for i, op in enumerate(["credit", "advance", "advance"], 1):
        run = api.move(run["id"], Move(command=uuid4(), version=i, revision=3, operation=op,
                       credit=third if i == 1 else None), db, a)["card"]
    assert run["step"] == f["steps"][3]["id"]
