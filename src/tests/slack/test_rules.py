from types import SimpleNamespace
import hmac
from src.app.slack_rules import signed, compare, current


def test_channel_mismatch():
    assert compare({1, 2}, {1:"U"}, {"X"}) == dict(missing=["U"], extra=["X"], unlinked=[2])
    assert not any(compare({1}, {1:"U"}, {"U"}).values())


def test_draft_cancel_and_stale():
    plan = SimpleNamespace(status="scheduled", plan_status="final", notification_final_digest="new")
    assert current(plan, "new") and not current(plan, "old")
    plan.plan_status = "draft"
    assert not current(plan, "new")
    plan.plan_status, plan.status = "final", "cancelled"
    assert not current(plan, "new")


def test_signed_delivery():
    key = "k"*32
    ts = "1700000000"
    mac = hmac.digest(key.encode(), b"1700000000:ok", "sha256").hex()
    assert signed(key, ts, b"ok", mac, int(ts))
    assert not signed(key, ts, b"ok", mac, int(ts)+301)
    assert not signed(key, ts, b"bad", mac, int(ts))


def test_invalid_signature_never_reaches_delivery(monkeypatch):
    import asyncio
    import pytest
    from fastapi import HTTPException
    from src.app import slack
    async def body():
        return b"{}"
    monkeypatch.setenv("FLOCKI_SLACK_CONSUMER_KEY","x"*32)
    with pytest.raises(HTTPException) as error:
        asyncio.run(slack.deliver(SimpleNamespace(body=body,headers={}),None))
    assert error.value.status_code==404


def test_task_channel_stops_on_drift(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from src.app import slack
    monkeypatch.setattr(slack,"links",lambda *_:{1:"U1"})
    monkeypatch.setattr(slack,"eligible",lambda *a,**kw:{1})
    monkeypatch.setattr(slack,"inspect_channel",lambda *_:{"extra":["U2"]})
    c={"routes":[dict(owner="group:1",kind="task",channel="C1",private=False)]}
    with pytest.raises(HTTPException) as error:
        slack.audience(None,c,"task","group:1")
    assert error.value.status_code==422
    assert slack.audience(None,c,"task","role:1")==[]


def test_selected_dms_honour_opt_out(monkeypatch):
    from src.app import slack
    monkeypatch.setattr(slack,"links",lambda *_:{1:"U1",2:"U2",3:"U3"})
    monkeypatch.setattr(slack,"eligible",lambda *a,**kw:{1,2})
    monkeypatch.setattr(slack,"read",lambda db,k:{"value":k=="mute:1"})
    c={"routes":[dict(owner="group:1",kind="task",private=True,recipients=[1,2,3])]}
    assert slack.audience(None,c,"task","group:1")==["U2"]


def test_plan_job_and_latest_revision_are_transactional(monkeypatch):
    from sqlalchemy import create_engine, select
    from sqlalchemy.orm import Session
    from src.app import slack
    monkeypatch.setenv("FLOCKI_SLACK_KEY","configured")
    engine=create_engine("sqlite://")
    slack.State.__table__.create(engine)
    slack.Job.__table__.create(engine)
    with Session(engine,autoflush=False) as db:
        slack.put(db,"config",dict(install="church",enabled=True,generation="1"))
        db.commit()
        slack.capture(db,"plan",10,digest="first")
        db.commit()
        first=db.scalar(select(slack.Job)).id
        slack.capture(db,"plan",10,600,digest="second")
        db.rollback()
        assert slack.read(db,"latest:10")=={"id":first}
        slack.capture(db,"plan",10,600,digest="third")
        db.commit()
        assert slack.read(db,"latest:10")["id"]!=first
        assert db.query(slack.Job).count()==2


def test_task_channel_accepts_an_eligible_subset_but_rejects_outsiders(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from src.app import slack

    # U2 is linked but hasn't joined the channel. Flocki member 3 has no Slack link.
    # U4 is linked to Flocki but doesn't have access to this group's task.
    links = {1: "U1", 2: "U2", 4: "U4"}
    eligible = {1, 2, 3}
    members = {"UBOT", "U1"}
    monkeypatch.setattr(slack, "links", lambda *_: links)
    monkeypatch.setattr(slack, "eligible", lambda *args, **kwargs: eligible)
    monkeypatch.setattr(slack, "slack", lambda *args, **kwargs: {
        "channel": {"is_member": True, "is_private": True},
    })
    monkeypatch.setattr(slack, "pages", lambda *args, **kwargs: iter(members))
    config = {"bot": "UBOT", "routes": [
        dict(owner="group:4", kind="task", channel="C1", private=False),
    ]}

    assert slack.inspect_channel(None, config, "group:4", "C1") == {
        "missing": ["U2"], "extra": [], "unlinked": [3],
    }
    assert slack.audience(None, config, "task", "group:4") == ["C1"]

    for outsider in ("U4", "U_UNLINKED"):
        members.add(outsider)
        with pytest.raises(HTTPException) as error:
            slack.audience(None, config, "task", "group:4")
        assert error.value.status_code == 422
        members.remove(outsider)


def test_legacy_channel_approvals_keep_every_owner_channel_pair():
    from src.app import slack

    config = {"routes": [
        {"owner": "group:1", "kind": "plan", "channel": "C1", "private": False},
        {"owner": "group:1", "kind": "task", "channel": "C2", "private": False},
        {"owner": "group:2", "kind": "plan", "channel": "C1", "private": False},
        {"owner": "role:1", "kind": "task", "channel": "", "private": True},
    ]}
    assert slack.channel_mappings(config) == [
        dict(owner="group:1", channel="C1", trusted_only=False),
        dict(owner="group:1", channel="C2", trusted_only=True),
        dict(owner="group:2", channel="C1", trusted_only=False),
    ]
    assert slack.channel_mappings({**config, "channel_mappings": []}) == []


def test_approving_a_channel_is_not_a_trigger_and_revoking_it_stops_legacy_channel_delivery(monkeypatch):
    from src.app import slack

    checked = []
    monkeypatch.setattr(slack, "links", lambda *_: {})
    monkeypatch.setattr(slack, "eligible", lambda *a, **kw: {1})
    monkeypatch.setattr(slack, "inspect_channel", lambda *a: checked.append(a[-2]) or {"extra": []})
    mapping = dict(owner="group:1", channel="C2", trusted_only=True)
    config = {"channel_mappings": [mapping], "routes": []}
    assert slack.audience(None, config, "task", "group:1") == []
    assert checked == []
    config["routes"] = [dict(owner="group:1", kind="task", channel="C2", private=False)]
    assert slack.audience(None, config, "task", "group:1") == ["C2"]
    assert checked == ["C2"]
    config["channel_mappings"] = []
    assert slack.audience(None, config, "task", "group:1") == []
    assert checked == ["C2"]


def test_mapping_save_is_separate_from_legacy_trigger_config(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from src.app import slack

    config = {"install": "demo", "generation": "same", "enabled": True,
              "routes": [dict(owner="group:1", kind="task", channel="C1", private=False)],
              "fields": {"5": ["instructions"]}}
    writes = []
    checked = []
    monkeypatch.setattr(slack, "admin", lambda *_: None)
    monkeypatch.setattr(slack, "read", lambda db, **kw: config)
    monkeypatch.setattr(slack, "put", lambda db, key, value: writes.append(value))
    monkeypatch.setattr(slack, "validate_mapping_owner", lambda db, owner: checked.append(owner))
    db = SimpleNamespace(commit=lambda: None)
    mapping = slack.ChannelMapping(owner="group:1", channel="C2", trusted_only=True)
    other = slack.ChannelMapping(owner="group:1", channel="C1", trusted_only=False)
    payload = slack.ChannelMappingsInput(mappings=[mapping, other])
    assert slack.save_channel_mappings(payload, db=db, actor=None) == {
        "channel_mappings": [mapping.model_dump(), other.model_dump()]
    }
    assert writes == [{**config, "channel_mappings": [mapping.model_dump(), other.model_dump()]}]
    assert checked == ["group:1"]
    with pytest.raises(HTTPException) as error:
        slack.save_channel_mappings(slack.ChannelMappingsInput(mappings=[mapping, mapping]), db=db, actor=None)
    assert error.value.status_code == 422


def test_channel_inspection_releases_the_session_before_slack(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from src.app import slack

    engine = create_engine("sqlite://")
    order = []
    original = slack.release_request_session

    def release(db):
        order.append("release")
        return original(db)

    monkeypatch.setattr(slack, "release_request_session", release)
    monkeypatch.setattr(slack, "links", lambda *_: {1: "U1"})
    monkeypatch.setattr(slack, "eligible", lambda *args, **kwargs: {1})
    monkeypatch.setattr(slack, "inspect_channel_members",
                        lambda *args, **kwargs: order.append("slack") or {"U1"})
    with Session(engine) as db:
        result = slack.inspect_channel_released(db, {"bot": "UBOT"}, "group:4", "C1")
    assert order == ["release", "slack"]
    assert result == {"missing": [], "extra": [], "unlinked": []}
    engine.dispose()


def test_directory_releases_the_session_before_slack(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from src.app import slack

    engine = create_engine("sqlite://")
    slack.State.__table__.create(engine)
    order = []
    original = slack.release_request_session

    def release(db):
        order.append("release")
        return original(db)

    monkeypatch.setattr(slack, "admin", lambda *_: None)
    monkeypatch.setattr(slack, "release_request_session", release)
    monkeypatch.setattr(slack, "fetch_directory", lambda *_: order.append("slack") or {"channels": {}, "members": {}})
    with Session(engine) as db:
        slack.put(db, "config", {"install": "one", "token": "mock"})
        db.commit()
        assert slack.directory(db, actor=None) == {"channels": {}, "members": {}}
    assert order == ["release", "slack"]
    engine.dispose()
