"""Shared attempt budgets and suppression checks for tests and rule deliveries."""
import hashlib
import os

from sqlalchemy.dialects.postgresql import insert as postgres
from sqlalchemy.dialects.sqlite import insert as sqlite

from src.app.domain_events.models import EmailCounter, EmailSuppression
from src.app.notifications.models import now


def digest(address):
    return hashlib.sha256(address.strip().casefold().encode()).hexdigest()


def reserve(db, address, tester=None):
    if db.get(EmailSuppression, digest(address)):
        return False
    try:
        limit = int(os.getenv("FLOCKI_EMAIL_DAILY_LIMIT", "100"))
    except ValueError:
        return False
    if not 0 < limit <= 1000000:
        return False
    insert = sqlite if db.get_bind().dialect.name == "sqlite" else postgres
    day = now().date().isoformat()
    budgets = [(day, limit)]
    if tester:
        budgets.insert(0, (f"{day}:test:{tester}", 5))
    for key, cap in budgets:
        stmt = insert(EmailCounter).values(key=key, count=1).on_conflict_do_update(
            index_elements=[EmailCounter.key], set_={"count": EmailCounter.count + 1},
            where=EmailCounter.count < cap)
        if not db.execute(stmt).rowcount:
            return False
    return True
