"""Authenticated encryption and redaction for Trello credentials."""
from __future__ import annotations

import hashlib
import hmac
import os
import re

from cryptography.fernet import Fernet, InvalidToken
from fastapi import HTTPException

CURRENT_KEY_VERSION = 1
_BEARER = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_TOKEN_FIELD = re.compile(
    r'("?(?:access_token|refresh_token|code_verifier|client_secret)"?\s*[:=]\s*"?)[^"\s,]+',
    re.IGNORECASE,
)


def encryption_key() -> str:
    key = os.getenv("FLOCKI_TRELLO_KEY", "")
    if len(key) < 32:
        raise HTTPException(503, "Trello is not configured on this server")
    return key


def _fernet(key: str | None = None) -> Fernet:
    raw = (key or encryption_key()).encode()
    try:
        return Fernet(raw)
    except (ValueError, TypeError) as exc:
        raise HTTPException(503, "Trello is not configured on this server") from exc


def encrypt_secret(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt_secret(blob: str, key_version: int | None = None) -> str:
    if key_version not in (None, CURRENT_KEY_VERSION):
        previous = os.getenv("FLOCKI_TRELLO_KEY_PREVIOUS", "")
        if not previous:
            raise HTTPException(503, "Trello credential could not be read")
    keys = [encryption_key()]
    previous = os.getenv("FLOCKI_TRELLO_KEY_PREVIOUS", "")
    if previous:
        keys.append(previous)
    last_error = None
    for key in keys:
        try:
            return _fernet(key).decrypt(blob.encode()).decode()
        except (InvalidToken, ValueError) as exc:
            last_error = exc
    raise HTTPException(503, "Trello credential could not be read") from last_error


def hash_state(state: str) -> str:
    return hashlib.sha256(state.encode()).hexdigest()


def states_match(provided: str, expected_hash: str) -> bool:
    if not provided or not expected_hash:
        return False
    return hmac.compare_digest(hash_state(provided), expected_hash)


def redact(value) -> str:
    text = str(value or "")
    text = _BEARER.sub(r"\1[redacted]", text)
    text = _TOKEN_FIELD.sub(r"\1[redacted]", text)
    for name in ("FLOCKI_TRELLO_KEY", "FLOCKI_TRELLO_KEY_PREVIOUS", "FLOCKI_TRELLO_CLIENT_SECRET"):
        secret = os.getenv(name, "")
        if secret:
            text = text.replace(secret, "[redacted]")
    return text
