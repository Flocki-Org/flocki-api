import pytest
from fastapi import HTTPException
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from src.app import slack


@pytest.fixture
def outbox(monkeypatch):
    engine = create_engine("sqlite://")
    slack.State.__table__.create(engine)
    slack.Job.__table__.create(engine)
    with Session(engine) as db:
        slack.put(db, "config", dict(install="install", generation="current", enabled=True))
        db.commit()
        monkeypatch.setenv("FLOCKI_SLACK_KEY", "configured")
        yield db


def tick(db, now):
    result = slack.process_outbox_one(db, now)
    db.commit()
    return result


def test_keeps_backoff_and_marks_failed_after_bounded_attempts(outbox, monkeypatch):
    db = outbox
    monkeypatch.setattr(slack.time, "time", lambda: 1000)
    monkeypatch.setattr(slack.outbox, "JITTER", False)
    slack.capture(db, "task", 1, version=1)
    db.commit()
    attempts = []

    def prepare(*_):
        return {"kind": "task", "config": {}, "ops": [], "audience": {"channels": ["C1"]}}

    def execute(*_):
        attempts.append(True)
        raise HTTPException(429, "Slack busy", headers={"Retry-After": "240"})

    monkeypatch.setattr(slack, "prepare_publish", prepare)
    monkeypatch.setattr(slack, "execute_publish", execute)
    job = db.query(slack.Job).one()
    assert slack.process(db, {"id": job.id}) == {"status": "ignored"}
    stamp = 1000
    for attempt in range(1, slack.OUTBOX_MAX_ATTEMPTS):
        assert tick(db, stamp) == "pending"
        job = db.query(slack.Job).one()
        assert job.attempts == attempt
        assert job.next_attempt >= stamp + 240
        stamp = job.next_attempt
    assert tick(db, stamp) == "failed"
    job = db.query(slack.Job).one()
    assert job.attempts == len(attempts) == slack.OUTBOX_MAX_ATTEMPTS
    assert job.outcome == "permanent"
    assert tick(db, stamp + 1000) is None


def test_preserves_legacy_queue_delay_and_resumes_after_pause(outbox, monkeypatch):
    db = outbox
    cfg = slack.read(db)
    slack.put(db, "config", {**cfg, "enabled": False})
    row = slack.Job(id="legacy", installation="install", kind="plan", target=1, created=1000,
                    status="queued", data={"delay": 600, "generation": "current"})
    db.add(row)
    db.commit()
    monkeypatch.setattr(slack, "prepare_publish", lambda *_: "sent")
    assert tick(db, 1200) is None and row.status == "queued"
    slack.put(db, "config", cfg)
    db.commit()
    assert tick(db, 1200) == "deferred" and row.next_attempt == 1600
    assert tick(db, 1599) is None
    assert tick(db, 1600) == "sent"
    assert tick(db, 1700) is None


def test_rolled_back_change_never_creates_a_job_and_changed_config_is_obsolete(outbox, monkeypatch):
    db = outbox
    monkeypatch.setattr(slack.time, "time", lambda: 1000)
    slack.capture(db, "task", 1, version=1)
    db.rollback()
    assert tick(db, 1000) is None
    slack.capture(db, "task", 1, version=1)
    slack.put(db, "config", {**slack.read(db), "generation": "changed"})
    db.commit()
    monkeypatch.setattr(slack, "prepare_publish", lambda *_: pytest.fail("slack should not be called"))
    assert tick(db, 1000) == "obsolete"


def test_channel_rule_supports_trusted_and_open_audiences(monkeypatch):
    monkeypatch.setattr(slack, "links", lambda *_: {})
    monkeypatch.setattr(slack, "eligible", lambda *a, **kw: {1})
    calls = []

    def inspect(db, config, owner, dest, sensitive):
        calls.append(sensitive)
        return {"extra": ["U_OUTSIDER"]}

    monkeypatch.setattr(slack, "inspect_channel", inspect)
    route = dict(owner="group:4", kind="plan", channel="C1", private=False)
    cfg = {"routes": [route]}
    assert slack.audience(None, cfg, "plan", "group:4") == ["C1"]
    route["trusted_only"] = True
    with pytest.raises(slack.ChannelMembershipMismatch):
        slack.audience(None, cfg, "plan", "group:4")
    route["kind"] = "task"
    with pytest.raises(slack.ChannelMembershipMismatch):
        slack.audience(None, cfg, "task", "group:4")
    route["trusted_only"] = False
    assert slack.audience(None, cfg, "task", "group:4") == ["C1"]
    assert calls == [False, False, True, False]
