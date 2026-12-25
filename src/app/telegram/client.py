"""Telegram Bot API client. Callers must never log tokens or bot URLs."""
from __future__ import annotations

import logging

import requests
from fastapi import HTTPException

from src.app.telegram.crypto import decrypt_token, redact

log = logging.getLogger(__name__)
TIMEOUT = 8
ALLOWED_UPDATES = ("message", "callback_query", "my_chat_member")


def call(token: str, method: str, **payload):
    url = f"https://api.telegram.org/bot{token}/{method}"
    try:
        response = requests.post(url, json=payload, timeout=TIMEOUT, allow_redirects=False)
        data = response.json()
    except (requests.RequestException, ValueError):
        log.warning("Telegram %s failed", method)
        raise HTTPException(503, "Telegram unavailable") from None
    if not data.get("ok"):
        log.warning("Telegram %s rejected (%s)", method, redact(data.get("description")))
        raise HTTPException(422, "Telegram rejected the request")
    return data.get("result")


def call_encrypted(blob: str, method: str, **payload):
    return call(decrypt_token(blob), method, **payload)
