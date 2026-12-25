"""Shared claim, lease, retry and outcome helpers for durable deliveries."""
from __future__ import annotations

import random
import re
from collections import Counter
from datetime import timedelta
from secrets import token_hex

COUNTERS = Counter()
_TENANT_CURSOR = 0

LEASE_SECONDS = 120
MAX_ATTEMPTS = 8
RETRY_BASE_SECONDS = 180
RETRY_CAP_SECONDS = 3600
ERROR_LIMIT = 180
JITTER = True

OUTCOME_SKIPPED = "skipped"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_PERMANENT = "permanent"
OUTCOME_TRANSIENT = "transient"
OUTCOME_SENT = "sent"

_SECRET = re.compile(
    r"(xox[baprs]-[\w-]+|Bearer\s+\S+|https://api\.telegram\.org/bot[^/\s]+|\b\d{6,}:[A-Za-z0-9_-]{20,}\b)",
    re.IGNORECASE,
)


def new_claim_token():
    return token_hex(16)


def new_correlation_id():
    return token_hex(16)


def lease_until(at, *, seconds=LEASE_SECONDS):
    return at + timedelta(seconds=seconds)


def lease_held(expires_at, at):
    return expires_at is not None and expires_at > at


def retry_delay(attempts, retry_after=None, *, jitter=None):
    """Exponential backoff with optional jitter, never shorter than retry-after."""
    if jitter is None:
        jitter = JITTER
    exponent = max(0, int(attempts) - 1)
    delay = min(RETRY_CAP_SECONDS, RETRY_BASE_SECONDS * (2 ** exponent))
    if jitter:
        delay = delay * (0.5 + random.random() * 0.5)
    if retry_after:
        delay = max(delay, int(retry_after))
    return max(1, int(delay))


def sanitise_error(value):
    text = " ".join(str(value or "").split())
    text = _SECRET.sub("[redacted]", text)
    return text[:ERROR_LIMIT] or None


def outcome_for_status(status):
    return {
        "sent": OUTCOME_SENT,
        "skipped": OUTCOME_SKIPPED,
        "obsolete": OUTCOME_CANCELLED,
        "cancelled": OUTCOME_CANCELLED,
        "blocked": OUTCOME_PERMANENT,
        "failed": OUTCOME_PERMANENT,
        "pending": OUTCOME_TRANSIENT,
    }.get(status)


def clear_claim(row):
    row.claim_token = None
    row.lease_expires_at = None


def stamp_claim(row, at, *, token=None):
    token = token or new_claim_token()
    row.claim_token = token
    row.lease_expires_at = lease_until(at)
    if not getattr(row, "correlation_id", None):
        row.correlation_id = new_correlation_id()
    if hasattr(row, "updated_at"):
        row.updated_at = at
    return token


def claimable(expires_at, at):
    return expires_at is None or expires_at <= at


def count(name, amount=1):
    COUNTERS[name] += amount
    return COUNTERS[name]


def snapshot():
    return dict(COUNTERS)


def reset_counters():
    COUNTERS.clear()


def rotate_tenants(tenants):
    """Round-robin the tenant list so one church cannot always run first."""
    global _TENANT_CURSOR
    rows = list(tenants)
    if not rows:
        return []
    start = _TENANT_CURSOR % len(rows)
    _TENANT_CURSOR += 1
    return rows[start:] + rows[:start]
