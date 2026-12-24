"""Gateway authentication and production fail-closed configuration."""

from __future__ import annotations

import hmac
import os

from src.app.database import running_on_render

GATEWAY_HEADER = "x-flocki-gateway-secret"
TENANT_HEADER = "x-flocki-tenant"
SECRET_ENV = "FLOCKI_GATEWAY_SECRET"
DEV_TENANT_ENV = "FLOCKI_DEV_TENANT"


def gateway_secret() -> str:
    return os.environ.get(SECRET_ENV, "")


def development_tenant() -> str:
    if running_on_render():
        return ""
    return os.environ.get(DEV_TENANT_ENV, "").strip().lower()


def verify_gateway_configuration() -> None:
    if not running_on_render():
        return
    secret = gateway_secret()
    if len(secret) < 32:
        raise RuntimeError("Configure FLOCKI_GATEWAY_SECRET in Render before serving production traffic.")


def secrets_match(provided: str, expected: str) -> bool:
    if not provided or not expected:
        return False
    return hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8"))


def request_is_healthcheck(method: str, path: str) -> bool:
    return method.upper() == "GET" and path == "/healthz"


def authenticate_gateway(headers) -> bool:
    """Return True when the request may proceed past gateway authentication."""
    expected = gateway_secret()
    provided = headers.get(GATEWAY_HEADER, "")
    if running_on_render():
        return secrets_match(provided, expected)
    if expected:
        return secrets_match(provided, expected)
    # Explicit local development: no Cloudflare secret required.
    return True
