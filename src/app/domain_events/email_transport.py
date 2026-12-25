"""Transactional mail providers receive fully rendered, single-recipient messages."""
import asyncio
import os
import re
from dataclasses import dataclass
from typing import Protocol

import httpx
from email_validator import EmailNotValidError, validate_email


class EmailBlocked(Exception):
    pass


class EmailRetry(Exception):
    def __init__(self, retry_after=None, *, uncertain: bool = False):
        super().__init__("Email provider temporarily unavailable")
        self.retry_after = retry_after
        self.uncertain = uncertain


@dataclass(frozen=True)
class Message:
    recipient: str
    subject: str
    text: str
    html: str


class Provider(Protocol):
    async def send(self, message: Message) -> None: ...


def address(value):
    try:
        return validate_email(value or "", check_deliverability=False, allow_smtputf8=False).normalized
    except EmailNotValidError:
        return None


class Mailtrap:
    def __init__(self, token, sender, endpoint):
        self.endpoint = endpoint
        self.token = token
        self.sender = sender

    async def send(self, message: Message):
        payload = {
            "from": {"email": self.sender},
            "to": [{"email": message.recipient}],
            "subject": message.subject, "text": message.text, "html": message.html,
        }
        try:
            async with asyncio.timeout(10), httpx.AsyncClient(timeout=7, follow_redirects=False) as client:
                response = await client.post(self.endpoint, json=payload,
                                             headers={"Authorization": f"Bearer {self.token}"})
        except (TimeoutError, httpx.RequestError):
            raise EmailRetry(uncertain=True) from None
        if response.status_code in (408, 429) or response.status_code >= 500:
            delay = response.headers.get("Retry-After", "")
            raise EmailRetry(int(delay) if re.fullmatch(r"[0-9]{1,9}", delay) else None)
        if not response.is_success:
            raise EmailBlocked()
        try:
            result = response.json()
        except ValueError:
            raise EmailBlocked() from None
        if not isinstance(result, dict) or result.get("success") is not True:
            raise EmailBlocked()
        ids = result.get("message_ids") or result.get("message_id")
        if isinstance(ids, list) and ids:
            return str(ids[0])[:64]
        if isinstance(ids, str) and ids:
            return ids[:64]
        return None


def provider() -> Provider | None:
    from src.app.tenancy.classification import CITYCHURCH_SLUG
    from src.app.tenancy.context import current_tenant

    tenant = current_tenant()
    # Unconfigured tenants must not inherit CityChurch Mailtrap credentials.
    if tenant is None or tenant.is_demo or tenant.slug != CITYCHURCH_SLUG:
        return None
    if os.getenv("FLOCKI_EMAIL_PROVIDER", "mailtrap").lower() != "mailtrap":
        return None
    mode = os.getenv("FLOCKI_EMAIL_MODE", "off")
    if mode == "live":
        endpoint = "https://send.api.mailtrap.io/api/send"
        token = os.getenv("FLOCKI_MAILTRAP_TOKEN", "").strip()
    elif mode == "sandbox":
        inbox = os.getenv("FLOCKI_MAILTRAP_SANDBOX_ID", "")
        if not re.fullmatch("[0-9]+", inbox):
            return None
        endpoint = f"https://sandbox.api.mailtrap.io/api/send/{inbox}"
        token = os.getenv("FLOCKI_MAILTRAP_SANDBOX_TOKEN", "").strip()
    else:
        return None
    sender = address(os.getenv("FLOCKI_EMAIL_FROM"))
    if sender and token and token.isascii() and token.isprintable():
        return Mailtrap(token, sender, endpoint)
    return None
