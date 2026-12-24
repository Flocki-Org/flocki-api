"""Authenticate church-host ingress before trusting a tenant label."""
import hmac
import re

from pydantic import SecretStr
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

GATEWAY_HEADER = b"x-flocki-gateway-secret"
TENANT_HEADER = b"x-flocki-tenant"
TENANT_LABEL = re.compile(rb"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
RESERVED = {b"admin", b"slack"}


class GatewayMiddleware:
    def __init__(self, app: ASGIApp, secret: SecretStr | None, required: bool = True):
        self.app = app
        self.expected = secret.get_secret_value().encode("utf-8") if secret else b""
        self.enabled = required or bool(self.expected)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if (
            scope["type"] != "http"
            or (scope["method"] == "GET" and scope["path"] == "/healthz")
            or not self.enabled
        ):
            await self.app(scope, receive, send)
            return

        # Reject duplicates rather than allowing proxies to disagree about precedence.
        headers = scope.get("headers", [])
        supplied = [value for name, value in headers if name.lower() == GATEWAY_HEADER]
        tenants = [value for name, value in headers if name.lower() == TENANT_HEADER]
        candidate = supplied[0] if len(supplied) == 1 else b""
        equal = hmac.compare_digest(candidate, self.expected)
        if (
            not self.expected
            or len(supplied) != 1
            or not equal
            or len(tenants) != 1
            or not TENANT_LABEL.fullmatch(tenants[0])
            or tenants[0] in RESERVED
        ):
            await JSONResponse(
                {"detail": "Gateway authentication required"},
                status_code=403,
                headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
            return
        # The tenant resolver must separately verify that this label is registered.
        await self.app(scope, receive, send)
