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
        from src.app.domain_events.registry import seed_catalogue
        seed_catalogue(db)
        actor = db.get(User, 1)
        data = Definition(name="Classes", steps=[
            dict(name=f"Class {i}", actions=[] if i == 3 else [dict(targets=["user:2", "group:1"])])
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
        def fail(*args, **kwargs):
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


def test_shared_task_override_and_advance(sample):
    db, actor, f = sample
    other = db.get(User, 2)
    fid = f["id"]
    api.edit(Definition(name="Visit", revision=2, steps=[
        dict(name="Call", owner="group:1", due_days=0),
        dict(name="Visit", owner="user:2")]), fid, db, actor)
    rid = api.enrol(fid, Enrol(person=3, revision=3, command=uuid4()), db, actor)["card"]["id"]
    assert not api.my_tasks(db, actor)
    task, = api.my_tasks(db, other)
    assert task["due"] and not task["overdue"] and task["owner_name"] == "Welcome"
    change = api.Assignment(operation="assign", version=1, revision=3, command=uuid4(),
                            assignee="user:1", deadline="2000-01-01")
    api.move(rid, change, db, actor)
    assert api.my_tasks(db, actor)[0]["overdue"]
    assert not api.my_tasks(db, other)
    with pytest.raises(HTTPException):
        api.move(rid, change.model_copy(update={"command": uuid4()}), db, actor)
    api.move(rid, Move(operation="advance", version=2, revision=3, command=uuid4()), db, actor)
    assert not api.my_tasks(db, actor)
    assert api.my_tasks(db, other)[0]["due"] is None
    api.move(rid, Move(operation="complete", version=3, revision=3, command=uuid4()), db, actor)
    assert not api.my_tasks(db, other)


def test_tasks_follow_active_membership_and_permissions(sample):
    db, actor, f = sample
    other = db.get(User, 2)
    rid = api.enrol(f["id"], Enrol(person=3, revision=2, command=uuid4()), db, actor)["card"]["id"]
    change = api.Assignment(operation="assign", version=1, revision=2, command=uuid4(),
                            assignee="group:1", deadline=None)
    api.move(rid, change, db, actor)
    assert len(api.my_tasks(db, other)) == 1
    db.delete(db.query(GroupMembership).one())
    db.commit()
    assert not api.my_tasks(db, other)
    db.delete(db.get(PersonRole, (2, 1)))
    db.commit()
    with pytest.raises(HTTPException) as exc:
        api.my_tasks(db, other)
    assert exc.value.status_code == 403


def test_notification_only_recipient_is_scoped_to_delivery(sample):
    db, actor, f = sample
    recipient = db.get(User, 2)
    db.delete(db.get(PersonRole, (2, 1)))
    db.commit()
    target = next(t for t in api.directory(db, actor) if t["key"] == "user:2")
    assert target["available"] and not target["assignable"]
    with pytest.raises(HTTPException):
        api.validate_owner(db, actor, "user:2")
    with pytest.raises(HTTPException):
        api.board(f["id"], "", None, 0, db, recipient)
    result = api.enrol(f["id"], Enrol(person=3, revision=2, command=uuid4()), db, actor)
    eid = db.query(Notice).one().target_id
    assert resolve_entry(db, recipient, eid)[1] == f"/notifications/flow-step/{eid}"
    assert api.notice_detail(eid, db, recipient) == dict(
        person="3", flow="Classes", step="Class 1", instructions="", due=None)
    with pytest.raises(HTTPException):
        api.notice_detail(eid, db, actor)
    recipient.enabled = False
    db.commit()
    assert not resolve_entry(db, recipient, eid)
    recipient.enabled = True
    db.commit()
    api.move(result["card"]["id"], Move(operation="advance", revision=2, version=1, command=uuid4()), db, actor)
    with pytest.raises(HTTPException):
        api.notice_detail(eid, db, recipient)


@pytest.mark.parametrize("role_key", ["elder", "deacon"])
def test_office_role_gains_full_flow_access_on_reseed(sample, role_key):
    from src.app.access.service import bootstrap_superadmin
    db, actor, f = sample
    db.add(Role(id=10, key=role_key, name=role_key.title(), name_key=role_key, system=True))
    db.add(PersonRole(person_id=3, role_id=10))
    officeholder = User(id=3, person_id=3)
    db.add(officeholder)
    db.commit()
    actor.password = "test-only"
    db.get(Role, 1).bootstrap_complete = True
    bootstrap_superadmin(db, actor.id)
    db.commit()
    assert api.has(db, officeholder, "people.view")
    assert api.has(db, officeholder, "people_flows.view")
    assert api.listing(db, officeholder)[0]["id"] == f["id"]
    assert len(api.board(f["id"], "", None, 0, db, officeholder)["columns"]) == 4
    rid = api.enrol(f["id"], Enrol(person=2, revision=2, command=uuid4()), db, officeholder)["card"]["id"]
    result = api.move(rid, Move(operation="advance", revision=2, version=1, command=uuid4()), db, officeholder)
    assert result["card"]["step"] == f["steps"][1]["id"]
    assert api.edit(Definition(name="New", steps=[dict(name="Start")]), None, db, officeholder)["id"]
    assert not api.has(db, officeholder, "people.sensitive_view")


def test_group_only_notice_revoked_when_membership_ends(sample):
    db, actor, f = sample
    db.delete(db.get(PersonRole, (2, 1)))
    api.edit(Definition(name="Welcome", revision=2, steps=[
        dict(name="Visit", actions=[dict(targets=["group:1"])])]), f["id"], db, actor)
    api.enrol(f["id"], Enrol(person=3, revision=3, command=uuid4()), db, actor)
    eid = db.query(Notice).one().target_id
    recipient = db.get(User, 2)
    assert api.notice_detail(eid, db, recipient)["step"] == "Visit"
    db.delete(db.query(GroupMembership).one())
    db.commit()
    assert resolve_entry(db, recipient, eid) is None
    with pytest.raises(HTTPException) as denied:
        api.notice_detail(eid, db, recipient)
    assert denied.value.status_code == 404


def test_card_thread_follows_steps_and_isolates_runs(sample):
    db, actor, f = sample
    def enrol(pid):
        return api.enrol(f["id"], Enrol(person=pid, revision=2, command=uuid4()), db, actor)["card"]["id"]

    rid, other = enrol(3), enrol(2)
    first = api.add_comment(rid, api.CommentInput(body="  Phoned  ", version=1), db, actor)
    assert first["body"] == "Phoned" and first["step"] == "Class 1"
    assert not api.comments(other, None, db, actor)["items"]
    api.move(rid, Move(operation="advance", revision=2, version=1, command=uuid4()), db, actor)
    with pytest.raises(HTTPException) as stale:
        api.add_comment(rid, api.CommentInput(body="Stale", version=1), db, actor)
    assert stale.value.status_code == 409
    second = api.add_comment(rid, api.CommentInput(body="Visited", version=2), db, actor)
    assert api.comments(rid, None, db, actor)["items"] == [second, first]
    assert api.comments(rid, second["id"], db, actor)["items"] == [first]
    with pytest.raises(ValueError):
        api.CommentInput(body="  ", version=2)


@pytest.mark.parametrize("key", ["user:2", "group:1", "role:1"])
def test_current_assignee_can_comment_without_progress(sample, monkeypatch, key):
    db, actor, f = sample
    other = db.get(User, 2)
    api.edit(Definition(name="Care", revision=2, steps=[
        dict(name="Call", owner=key, instructions="Arrange a visit")]), f["id"], db, actor)
    rid = api.enrol(f["id"], Enrol(person=3, revision=3, command=uuid4()), db, actor)["card"]["id"]
    assert api.my_tasks(db, other)[0]["owner_key"] == key
    monkeypatch.setattr(api, "has", lambda db, user, permission: False)
    data = api.CommentInput(body="Called", version=1)
    assert api.add_comment(rid, data, db, other)["body"] == "Called"
    monkeypatch.setattr(api, "assignment_keys", lambda db, user: [])
    with pytest.raises(HTTPException) as denied:
        api.add_comment(rid, data, db, other)
    assert denied.value.status_code == 403
    other.enabled = False
    with pytest.raises(HTTPException) as hidden:
        api.comments(rid, None, db, other)
    assert hidden.value.status_code == 403


@pytest.mark.parametrize("mode", ["channel", "outsiders", "same_dm", "unlinked", "muted",
                                  "disabled", "removed", "stale", "notice_only", "relaxed"])
def test_pending_pre_migration_step_slack_delivery(sample, monkeypatch, mode):
    from src.app import slack
    from src.app.people_flows.models import Run, Step

    db, actor, f = sample
    step = db.query(Step).filter_by(flow=f["id"]).order_by(Step.position).first()
    step.name = "Send welcome email"
    step.instructions = "Use the approved welcome template."
    step.owner = None if mode == "notice_only" else "user:2" if mode == "same_dm" else "group:1"
    # Overlapping group and individually named targets still produce one DM.
    step.actions = [*step.actions, {"enabled": True, "targets": ["user:2", "user:1"]}]
    c = dict(install="church", enabled=True, generation="1",
             routes=[dict(owner="group:1", kind="task", channel="C1", private=False,
                          trusted_only=False if mode == "relaxed" else None)],
             fields={str(f["id"]): ["name", "instructions"]})
    slack.put(db, "config", c)
    if mode != "unlinked":
        slack.put(db, "link:2", dict(verified=True, install="church", slack="U2"))
    if mode == "muted":
        slack.put(db, "mute:2", dict(value=True))
    db.commit()

    calls = []
    monkeypatch.setenv("FLOCKI_SLACK_KEY", "enabled")
    monkeypatch.setenv("FLOCKI_SLACK_WEB_ORIGIN", "https://flocki.test")
    monkeypatch.setattr(slack, "links", lambda *_: {} if mode == "unlinked" else {2: "U2"})
    monkeypatch.setattr(slack, "inspect_channel", lambda *_: {"extra": ["U3"] if mode in {"outsiders", "relaxed"} else []})

    def fake_slack(config, method, **message):
        assert method == "chat.postMessage"
        calls.append(message)
        return dict(channel=message["channel"], ts="1.2")

    monkeypatch.setattr(slack, "slack", fake_slack)
    cmd = Enrol(person=3, revision=2, command=uuid4())
    result = api.enrol(f["id"], cmd, db, actor)
    assert api.enrol(f["id"], cmd, db, actor) == result
    from src.app.domain_events.models import Rule
    from src.app.domain_events.flow_rules import ENTER
    assert not db.query(slack.Job).filter_by(kind="step_notice").count()
    # Simulate a queued DM from before cutover.
    dm_rule = Rule(step_id=step.id, event_type=ENTER, target_kind="slack_dm", target_id="2", created_by=1)
    db.add(dm_rule)
    slack.capture(db, "step_notice", result["card"]["id"], version=1, revision=f["revision"],
                  entry=db.query(Notice).one().target_id, recipient=2)
    db.commit()
    notice = db.query(slack.Job).filter_by(kind="step_notice").one()
    task = db.query(slack.Job).filter_by(kind="task").one()
    assert notice.data["recipient"] == 2
    assert db.query(Notice).one().user_id == 2
    if mode == "disabled":
        db.get(User, 2).enabled = False
    if mode == "removed":
        db.delete(dm_rule)
    if mode == "stale":
        db.get(Run, task.target).version += 1
    db.commit()

    # Process the DM first: deduplication does not depend on poll ordering.
    task.next_attempt = notice.next_attempt + 1
    db.commit()
    notice_result = slack.process_outbox_one(db, now=notice.next_attempt)
    db.commit()
    task_result = slack.process_outbox_one(db, now=task.next_attempt)
    db.commit()
    assert notice_result == {"same_dm": "deduplicated", "unlinked": "skipped", "muted": "skipped",
                             "disabled": "obsolete", "removed": "obsolete", "stale": "obsolete"}.get(mode, "sent")
    if mode in {"outsiders", "notice_only"}:
        assert task_result == "blocked"
    for message in calls:
        if "blocks" in message and not (mode == "relaxed" and message["channel"] == "C1"):
            assert message["blocks"][0]["text"]["text"] == "Send welcome email"
    assert [m["channel"] for m in calls].count("U2") == (1 if mode in {
        "channel", "outsiders", "same_dm", "notice_only", "relaxed"} else 0)
    if mode in {"channel", "outsiders", "notice_only"}:
        dm = next(m for m in calls if m["channel"] == "U2")
        assert "Task complete" not in str(dm)
        assert "Use the approved welcome template." not in str(dm)
        assert "/notifications/flow-step/" in str(dm)
    if mode == "channel":
        channel = next(m for m in calls if m["channel"] == "C1")
        assert "Use the approved welcome template." in str(channel)
        assert "Task complete" in str(channel)
    if mode == "relaxed":
        channel_post, = [m for m in calls if m["channel"] == "C1"]
        assert "review in Flocki" in channel_post["text"]
        assert "Send welcome email" not in str(channel_post)
        assert "Use the approved welcome template." not in str(channel_post)
        assert "Task complete" not in str(channel_post)
    if mode == "outsiders":
        channel_post, = [m for m in calls if m["channel"] == "C1"]
        assert "membership doesn’t match" in channel_post["text"]
        assert "Send welcome email" not in str(channel_post)
        assert "blocks" not in channel_post
        # An admin can retry with the same membership; don't repeat the warning.
        task.status = "pending"
        db.commit()
        assert slack.process_outbox_one(db, now=task.next_attempt) == "blocked"
        assert len([m for m in calls if m["channel"] == "C1"]) == 1


def test_outbox_retries_only_the_failed_task_destination(sample, monkeypatch):
    from src.app import slack
    from src.app.people_flows.models import Step

    db, actor, f = sample
    step = db.query(Step).filter_by(flow=f["id"]).order_by(Step.position).first()
    db.add(GroupMembership(group_id=1, person_id=1))
    step.owner, step.actions = "group:1", []
    config = dict(install="church", enabled=True, generation="one", fields={},
                  routes=[dict(owner="group:1", kind="task", private=True, recipients=[1, 2])])
    slack.put(db, "config", config)
    db.commit()
    monkeypatch.setenv("FLOCKI_SLACK_KEY", "enabled")
    monkeypatch.setenv("FLOCKI_SLACK_WEB_ORIGIN", "https://flocki.test")
    monkeypatch.setattr(slack, "links", lambda *_: {1: "U1", 2: "U2"})
    calls = []

    def post(c, method, *, channel, **kw):
        assert method == "chat.postMessage"
        calls.append(channel)
        if calls == ["U1", "U2"]:
            raise HTTPException(503, "Slack unavailable")
        return dict(channel="D" + channel, ts="1.2")

    monkeypatch.setattr(slack, "slack", post)
    result = api.enrol(f["id"], Enrol(person=3, revision=2, command=uuid4()), db, actor)
    job = db.query(slack.Job).one()
    now = job.next_attempt
    assert slack.process_outbox_one(db, now) == "pending"
    db.commit()
    assert job.next_attempt == now + 180
    assert slack.process_outbox_one(db, now + 180) == "sent"
    db.commit()
    assert calls == ["U1", "U2", "U2"]
    thread = slack.read(db, "thread:"+str(result["card"]["id"]))
    assert {m["channel"] for m in thread["messages"]} == {"DU1", "DU2"}


def test_transition_domain_events_follow_effective_owner_and_command_idempotency(sample, monkeypatch):
    from datetime import date

    from src.app.domain_events import registry
    from src.app.people_flows.models import Step

    db, actor, flow = sample
    for stage, owner in zip(flow["steps"], ("group:1", "role:1", "group:1", "role:1")):
        db.get(Step, stage["id"]).owner = owner
    db.commit()
    published = []

    def publish(session, key, **ids):
        assert session is db and session.in_transaction()
        published.append((key, ids))

    monkeypatch.setattr(registry, "publish", publish)
    enrol = Enrol(person=3, revision=2, command=uuid4())
    rid = api.enrol(flow["id"], enrol, db, actor)["card"]["id"]
    api.enrol(flow["id"], enrol, db, actor)
    assign = api.Assignment(operation="assign", version=1, revision=2, command=uuid4(),
                            assignee="role:1", deadline=None)
    api.move(rid, assign, db, actor)
    api.move(rid, assign, db, actor)
    api.move(rid, assign.model_copy(update={
        "version": 2, "command": uuid4(), "assignee": "user:2",
    }), db, actor)
    # User 2 is in both the group and the role. Neither gets tagged for an
    # individual assignment, and changing only the deadline adds no event.
    api.move(rid, assign.model_copy(update={
        "version": 3, "command": uuid4(), "assignee": "user:2", "deadline": date(2026, 12, 24),
    }), db, actor)
    for version in (4, 5, 6):
        api.move(rid, Move(command=uuid4(), revision=2, version=version, operation="advance"), db, actor)
    api.move(rid, assign.model_copy(update={
        "version": 7, "command": uuid4(), "assignee": "group:1",
    }), db, actor)
    api.move(rid, Move(command=uuid4(), revision=2, version=8, operation="complete"), db, actor)

    assert published == [(key, dict(
        entity_id=rid, actor_id=actor.id, scope_id=group_id, scope_role_id=role_id,
    )) for key, group_id, role_id in [
        ("people_flow.enrolled", 1, None),
        ("people_flow.task_assigned", None, 1),
        ("people_flow.task_assigned", None, None),
        ("people_flow.task_advanced", None, 1),
        ("people_flow.task_advanced", 1, None),
        ("people_flow.task_advanced", None, 1),
        ("people_flow.task_assigned", 1, None),
        ("people_flow.task_completed", 1, None),
    ]]


def test_role_recipients_rejected_and_mixed_actions_cleaned(sample):
    from pydantic import ValidationError
    from src.app.schema_updates import _remove_role_recipients
    from src.app.people_flows.models import Step
    from src.app.people_flows.service import eligible

    db, actor, flow = sample
    with pytest.raises(ValidationError):
        Definition(name="Care", steps=[dict(name="Contact", actions=[dict(targets=["role:1"])])])
    assert not eligible(db, ["role:1"])
    step = db.query(Step).filter_by(flow=flow["id"]).first()
    step.actions = [dict(targets=["role:1"]), dict(targets=["group:1", "role:1", "user:2"], enabled=True)]
    db.flush()
    _remove_role_recipients(db.connection())
    db.refresh(step)
    assert step.actions == [dict(targets=["group:1", "user:2"], enabled=True)]


def test_shared_step_rules_reorder_duplicate_and_disable(sample):
    from src.app.domain_events import router as rules
    from src.app.domain_events.models import Rule, DomainEvent, Delivery
    from src.app.domain_events.flow_rules import ENTER, COMPLETE
    from src.app.domain_events.dispatch import matching_rules
    db, actor, flow = sample
    first = flow["steps"][0]["id"]
    page = rules.list_rules(False, db, actor)
    bound = [r for r in page["rules"] if r.get("step_id") == first]
    assert len(bound) == 2
    for row in bound:
        rules.delete_rule(row["id"], db, actor)
    payload = rules.RuleInput(event_type=COMPLETE, step_id=first, target_kind="group", target_id="1")
    with pytest.raises(HTTPException):
        rules.create_rule(payload.model_copy(update={"step_id": None}), db, actor)
    rule = rules.create_rule(payload, db, actor)
    clone = api.lifecycle(flow["id"], "duplicate", 2, db, actor)
    copied = db.query(Rule).filter_by(step_id=clone["steps"][0]["id"]).one()
    assert copied.id != rule["id"] and copied.event_type == COMPLETE
    steps = [dict(id=s["id"], name=s["name"]) for s in flow["steps"]]
    steps[1:] = reversed(steps[1:])
    updated = api.edit(Definition(name="Changed", revision=2, steps=steps), flow["id"], db, actor)
    assert [s["id"] for s in updated["steps"]] == [s["id"] for s in steps]
    rid = api.enrol(flow["id"], Enrol(person=3, revision=3, command=uuid4()), db, actor)["card"]["id"]
    assert not db.query(Notice).count()
    api.move(rid, Move(operation="advance", revision=3, version=1, command=uuid4()), db, actor)
    event = db.query(DomainEvent).filter_by(event_type="people_flow.task_advanced").one()
    assert {r.event_type for r in db.scalars(matching_rules(event))} == {ENTER, COMPLETE}
    assert db.query(Delivery).one().status == "sent"


def test_step_rule_migration_is_idempotent_and_silent(sample):
    from src.app.domain_events.flow_rules import migrate
    from src.app.domain_events.models import Rule, DomainEvent
    db, actor, flow = sample
    step = db.get(api.Step, flow["steps"][2]["id"])
    step.actions = [dict(enabled=False, targets=["user:2", "group:1", "role:1"])]
    db.flush()
    migrate(db.connection())
    migrate(db.connection())
    db.refresh(step)
    assert step.actions == [] and not db.query(DomainEvent).count()
    rows = db.query(Rule).filter_by(step_id=step.id).all()
    assert sorted(r.target_kind for r in rows) == ["group", "person", "slack_dm"]
    assert all(not r.enabled and not r.notify_actor for r in rows)


def test_new_flow_binds_staged_rules_only_after_validation(sample):
    from src.app.domain_events import router as rules
    from src.app.domain_events.flow_rules import ENTER
    db, actor, flow = sample
    data = Definition(name="Visits", steps=[dict(name="Call", rules=[
        dict(event_type=ENTER, target_kind="group", target_id="1", notify_actor=False)])])
    created = api.edit(data, None, db, actor)
    step = created["steps"][0]
    stored, = [r for r in rules.list_rules(False, db, actor)["rules"] if r.get("step_id") == step["id"]]
    assert stored["target_id"] == "1" and not stored["notify_actor"]
    assert step["audience"] == ["group"] and not db.query(Notice).count()
    data.steps[0].rules[0].event_type = "person.created"
    with pytest.raises(HTTPException) as invalid:
        api.edit(data, None, db, actor)
    assert invalid.value.status_code == 422
    db.rollback()
    assert db.query(api.Flow).filter_by(name="Visits").count() == 1
