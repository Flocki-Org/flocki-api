"""Authenticated encryption and redaction for Telegram credentials."""
from __future__ import annotations

import hashlib
import hmac
import os
import re

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

_TOKEN_URL = re.compile(r"https://api\.telegram\.org/bot[^/\s]+", re.IGNORECASE)
_BOT_TOKEN = re.compile(r"\b\d{6,}:[A-Za-z0-9_-]{20,}\b")


def encryption_key() -> str:
    key = os.getenv("FLOCKI_TELEGRAM_KEY", "")
    if len(key) < 32:
        raise HTTPException(503, "Telegram is not configured on this server")
    return key


def _fernet(key: str | None = None) -> Fernet:
    raw = (key or encryption_key()).encode()
    try:
        return Fernet(raw)
    except (ValueError, TypeError) as exc:
        raise HTTPException(503, "Telegram is not configured on this server") from exc


def encrypt_token(token: str) -> str:
    return _fernet().encrypt(token.encode()).decode()


def decrypt_token(blob: str) -> str:
    keys = [encryption_key()]
    previous = os.getenv("FLOCKI_TELEGRAM_KEY_PREVIOUS", "")
    if previous:
        keys.append(previous)
    last_error = None
    for key in keys:
        try:
            return _fernet(key).decrypt(blob.encode()).decode()
        except (InvalidToken, ValueError) as exc:
            last_error = exc
    raise HTTPException(503, "Telegram credential could not be read") from last_error


def hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def secrets_match(provided: str, expected_hash: str) -> bool:
    if not provided or not expected_hash:
        return False
    return hmac.compare_digest(hash_secret(provided), expected_hash)


def redact(value) -> str:
    text = str(value or "")
    text = _TOKEN_URL.sub("https://api.telegram.org/bot[redacted]", text)
    text = _BOT_TOKEN.sub("[redacted]", text)
    key = os.getenv("FLOCKI_TELEGRAM_KEY", "")
    if key:
        text = text.replace(key, "[redacted]")
    return text
