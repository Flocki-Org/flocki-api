from datetime import timedelta

from src.app.domain_events import outbox
from src.app.notifications.models import now


def test_retry_delay_honours_retry_after_and_bounds_attempts():
    assert outbox.retry_delay(1, 240, jitter=False) == 240
    assert outbox.retry_delay(2, None, jitter=False) == 360
    assert outbox.retry_delay(8, None, jitter=False) == outbox.RETRY_CAP_SECONDS
    delayed = outbox.retry_delay(1, None, jitter=True)
    assert outbox.RETRY_BASE_SECONDS * 0.5 <= delayed <= outbox.RETRY_BASE_SECONDS


def test_sanitise_error_redacts_secrets_and_truncates():
    text = outbox.sanitise_error("Bearer abc.def xoxb-123 https://api.telegram.org/botTOKEN/sendMessage " + ("x" * 300))
    assert "abc.def" not in text
    assert "xoxb-123" not in text
    assert "botTOKEN" not in text
    assert len(text) <= outbox.ERROR_LIMIT


def test_claim_helpers_stamp_and_clear_leases():
    class Row:
        claim_token = None
        lease_expires_at = None
        correlation_id = None
        updated_at = None

    row = Row()
    stamp = now()
    token = outbox.stamp_claim(row, stamp)
    assert row.claim_token == token
    assert row.correlation_id
    assert outbox.lease_held(row.lease_expires_at, stamp)
    assert not outbox.claimable(row.lease_expires_at, stamp)
    assert outbox.claimable(row.lease_expires_at, stamp + timedelta(seconds=outbox.LEASE_SECONDS))
    outbox.clear_claim(row)
    assert row.claim_token is None and row.lease_expires_at is None
    assert outbox.outcome_for_status("obsolete") == "cancelled"
    assert outbox.outcome_for_status("blocked") == "permanent"
    assert outbox.outcome_for_status("pending") == "transient"


def test_tenant_rotation_and_structured_counters():
    outbox._TENANT_CURSOR = 0
    outbox.reset_counters()
    first = outbox.rotate_tenants(["a", "b", "c"])
    second = outbox.rotate_tenants(["a", "b", "c"])
    third = outbox.rotate_tenants(["a", "b", "c"])
    assert first != second != third
    assert set(first) == set(second) == {"a", "b", "c"}
    assert outbox.count("fan_out", 2) == 2
    assert outbox.snapshot()["fan_out"] == 2
    outbox.reset_counters()
    assert outbox.snapshot() == {}
