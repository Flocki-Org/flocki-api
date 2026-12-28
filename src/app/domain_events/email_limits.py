"""Shared attempt budgets and suppression checks for tests and rule deliveries."""
import hashlib
import os

from sqlalchemy.dialects.postgresql import insert as postgres
from sqlalchemy.dialects.sqlite import insert as sqlite

from src.app.i18n import tr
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


def release(db, address, tester=None):
    """Undo a reservation when a definite send failure did not consume it."""
    day = now().date().isoformat()
    keys = [day]
    if tester:
        keys.insert(0, f"{day}:test:{tester}")
    for key in keys:
        row = db.get(EmailCounter, key)
        if row and row.count > 0:
            row.count -= 1
    return True


def unsubscribe_cipher():
    import base64
    import hmac
    from cryptography.fernet import Fernet
    from src.app.domain_events.email_transport import EmailBlocked

    key = os.getenv("FLOCKI_SECRET_KEY")
    if not key:
        raise EmailBlocked()
    derived = hmac.digest(key.encode(), b"flocki/email/unsubscribe/v1", "sha256")
    return Fernet(base64.urlsafe_b64encode(derived))


def with_unsubscribe(message, user_id, group_id=None):
    from dataclasses import replace
    from html import escape
    from src.app.domain_events.dispatch import email_origin
    from src.app.domain_events.email_transport import EmailBlocked

    origin = email_origin()
    if not origin:
        raise EmailBlocked()
    payload = f"{user_id}:{digest(message.recipient)}:{group_id or 0}".encode()
    token = unsubscribe_cipher().encrypt(payload).decode()
    url = f"{origin}/unsubscribe#{token}"
    label = tr("Manage email preferences or unsubscribe")
    footer = (f'<p style="text-align:center;font:14px Arial,sans-serif">'
              f'<a style="color:#475569" href="{escape(url)}">{label}</a></p>')
    return replace(message, text=f"{message.text}\\n\\n{label}: {url}",
                   html=message.html.replace("</body>", footer + "</body>"))
