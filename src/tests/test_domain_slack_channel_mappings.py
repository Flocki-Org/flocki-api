from src.app import slack
from src.app.domain_events.dispatch import slack_destination
from src.app.domain_events.router import configured_channel_routes
from src.app.people_flows import service


def test_notification_rules_use_canonical_channel_mappings(monkeypatch):
    config = {"install": "workspace", "legacy_marker": True}
    calls = []
    expected = [dict(owner="group:20", channel="C_WELCOME", trusted_only=True)]

    def mappings(cfg):
        calls.append(cfg)
        return expected

    monkeypatch.setattr(slack, "channel_mappings", mappings, raising=False)
    assert configured_channel_routes(None, config) == expected
    assert configured_channel_routes(None, {}) == []
    assert calls == [config]


def test_unscoped_slack_channel_uses_intersection_of_trusted_group_and_role(monkeypatch):
    cfg = {"install": "workspace", "enabled": True, "token": "encrypted", "bot": "bot"}
    mappings = [
        dict(owner="group:20", channel="C_WELCOME", trusted_only=True),
        dict(owner="role:28", channel="C_WELCOME", trusted_only=True),
        dict(owner="group:21", channel="C_WELCOME", trusted_only=False),
    ]
    eligible = {"group:20": {1, 2, 4}, "role:28": {2, 3, 4}}

    def trusted(db, owner, *, assignment):
        assert assignment is False
        return eligible[owner[0]]

    monkeypatch.setattr(slack, "read", lambda *_: cfg)
    monkeypatch.setattr(slack, "channel_mappings", lambda cfg: mappings, raising=False)
    monkeypatch.setattr(slack, "links", lambda *_: {1: "U1", 2: "U2", 3: "U3"})
    monkeypatch.setattr(service, "eligible", trusted)
    assert slack_destination(None, None, "C_WELCOME") == (cfg, {"U2"})
    assert slack_destination(None, 20, "C_WELCOME") == (cfg, {"U1", "U2"})
    assert slack_destination(None, 21, "C_WELCOME") == (cfg, None)
    assert slack_destination(None, 22, "C_WELCOME") is None
    assert slack_destination(None, None, "C_UNMAPPED") is None
    eligible["role:28"] = {3, 4}
    assert slack_destination(None, None, "C_WELCOME") is None
