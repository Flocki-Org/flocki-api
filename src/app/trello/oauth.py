"""Trello OAuth 2.0 confidential-client helpers. Tokens never leave this module unredacted."""
from __future__ import annotations

import base64
import hashlib
import logging
import os
import secrets
from urllib.parse import urlencode

import requests
from fastapi import HTTPException

from src.app.database import running_on_render
from src.app.tenancy.context import current_tenant
from src.app.tenancy.links import tenant_web_origin
from src.app.tenancy.slugs import normalize_slug
from src.app.trello.crypto import redact

log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://auth.atlassian.com/authorize"
TOKEN_URL = "https://auth.atlassian.com/oauth/token"
MEMBER_URL = "https://api.trello.com/1/members/me"
REQUIRED_SCOPES = ("read:board:trello", "write:board:trello", "offline_access")
FORBIDDEN_SCOPES = (
    "read:member:trello",
    "write:member:trello",
    "write:board:membership:trello",
    "write:organization:trello",
    "write:organization:membership:trello",
)
STATE_TTL_SECONDS = 600
REFRESH_SKEW_SECONDS = 60
REFRESH_TTL_SECONDS = 90 * 24 * 3600


def _setting(name: str) -> str:
    value = os.getenv("FLOCKI_TRELLO_" + name, "")
    if not value:
        raise HTTPException(503, "Trello is not configured on this server")
    return value


def requested_scopes() -> tuple[str, ...]:
    # Workspace listing uses member boards with organization=true. Do not request organisation or member scopes.
    return REQUIRED_SCOPES


def redirect_uri() -> str:
    override = os.getenv("FLOCKI_TRELLO_REDIRECT", "").rstrip("/")
    if override:
        return override
    if running_on_render():
        tenant = current_tenant()
        if tenant is None or normalize_slug(tenant.slug) != tenant.slug:
            raise HTTPException(400, "Tenant is required")
        return f"https://{tenant.slug}.flocki.cloud/api/integrations/trello/callback"
    origin = os.getenv("FLOCKI_DEV_API_ORIGIN", "http://127.0.0.1:8000").rstrip("/")
    return f"{origin}/integrations/trello/callback"


def settings_return_url(*, code: str | None = None, state: str | None = None, error: str | None = None) -> str:
    """Church Trello settings URL. Query carries OAuth return values, never tokens."""
    origin = tenant_web_origin()
    if not origin:
        raise HTTPException(400, "Tenant is required")
    params = []
    if code:
        params.append(("code", code))
    if state:
        params.append(("state", state))
    if error:
        params.append(("error", error))
    query = urlencode(params)
    path = f"{origin}/settings/integrations/trello"
    return f"{path}?{query}" if query else path


def browser_oauth_return(accept: str | None, fetch_dest: str | None = None) -> bool:
    if (fetch_dest or "").lower() == "document":
        return True
    return "text/html" in (accept or "").lower()


def new_pkce() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
    return verifier, challenge


def authorization_url(*, state: str, challenge: str, redirect: str) -> str:
    params = {
        "client_id": _setting("CLIENT_ID"),
        "scope": " ".join(requested_scopes()),
        "redirect_uri": redirect,
        "response_type": "code",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return AUTHORIZE_URL + "?" + urlencode(params)


def _token_request(payload: dict) -> dict:
    body = {
        "client_id": _setting("CLIENT_ID"),
        "client_secret": _setting("CLIENT_SECRET"),
        **payload,
    }
    try:
        response = requests.post(
            TOKEN_URL,
            json=body,
            timeout=8,
            allow_redirects=False,
            headers={"Content-Type": "application/json"},
        )
    except requests.RequestException:
        raise HTTPException(503, "Trello unavailable") from None
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(503, "Trello unavailable") from None
    if response.status_code >= 500:
        raise HTTPException(503, "Trello unavailable")
    if response.status_code >= 400 or not isinstance(data, dict) or data.get("error"):
        error = str((data or {}).get("error") or "authorisation_failed")
        log.warning("Trello token request failed (%s)", redact(error))
        raise HTTPException(422, "Trello authorisation failed")
    if not data.get("access_token"):
        raise HTTPException(422, "Trello authorisation failed")
    return data


def exchange_code(*, code: str, verifier: str, redirect: str) -> dict:
    return _token_request({
        "grant_type": "authorization_code",
        "code": code,
        "code_verifier": verifier,
        "redirect_uri": redirect,
    })


def refresh_tokens(refresh_token: str) -> dict:
    return _token_request({
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
    })


def granted_scopes(payload: dict) -> set[str]:
    raw = payload.get("scope") or ""
    if isinstance(raw, (list, tuple)):
        return {str(item).strip() for item in raw if str(item).strip()}
    return {part for part in str(raw).replace(",", " ").split() if part}


def require_scopes(payload: dict) -> list[str]:
    granted = granted_scopes(payload)
    missing = [scope for scope in REQUIRED_SCOPES if scope not in granted]
    extra_forbidden = [scope for scope in FORBIDDEN_SCOPES if scope in granted]
    if missing or extra_forbidden or not payload.get("refresh_token"):
        raise HTTPException(422, "Trello did not grant the requested permissions")
    return sorted(granted)


def fetch_member(access_token: str) -> dict:
    try:
        response = requests.get(
            MEMBER_URL,
            params={"fields": "id,username,fullName"},
            headers={"Authorization": "Bearer " + access_token},
            timeout=8,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise HTTPException(503, "Trello unavailable") from None
    if response.status_code in {401, 403}:
        raise HTTPException(422, "Trello authorisation failed")
    if response.status_code >= 400:
        raise HTTPException(503, "Trello unavailable")
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(503, "Trello unavailable") from None
    if not isinstance(data, dict) or not data.get("id"):
        raise HTTPException(422, "Trello authorisation failed")
    return data
