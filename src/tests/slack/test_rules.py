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
