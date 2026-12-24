"""ASGI middleware: gateway authentication, tenant resolution, lifecycle gates."""

from __future__ import annotations

import json
from typing import Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from src.app.database import SessionLocal, running_on_render
from src.app.tenancy.context import TenantContext, reset_tenant, set_tenant
from src.app.tenancy.gateway import (
    TENANT_HEADER,
    authenticate_gateway,
    development_tenant,
    request_is_healthcheck,
)
from src.app.tenancy.registry import lookup_tenant
from src.app.tenancy.session import bind_control_session, install_session_hooks
from src.app.tenancy.slugs import normalize_slug

PENDING_PREFIXES = (
    "/tenant/bootstrap",
    "/tenant/setup",
)
PUBLIC_FIXED = {
    ("GET", "/"): b"Flocki",
}


def _json(status: int, detail: str) -> tuple[int, bytes]:
    return status, json.dumps({"detail": detail}).encode()


class TenantGatewayMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app
        install_session_hooks()

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        headers = {key.decode().lower(): value.decode() for key, value in scope.get("headers", [])}

        if request_is_healthcheck(method, path):
            await self.app(scope, receive, send)
            return

        if running_on_render() and path in {"/docs", "/redoc", "/openapi.json"}:
            await _send(send, 404, b'{"detail":"Not found"}')
            return

        if not authenticate_gateway(headers):
            await _send(send, 403, b'{"detail":"Forbidden"}')
            return

        if (method, path) in PUBLIC_FIXED and not headers.get(TENANT_HEADER) and not development_tenant():
            await _send(send, 200, PUBLIC_FIXED[(method, path)], content_type=b"text/plain; charset=utf-8")
            return

        raw_slug = headers.get(TENANT_HEADER) or development_tenant()
        if not raw_slug:
            await _send(send, 400, b'{"detail":"Tenant is required"}')
            return
        slug = normalize_slug(raw_slug)
        if slug is None:
            await _send(send, 400, b'{"detail":"Tenant is invalid"}')
            return

        tenant = None
        db = SessionLocal()
        try:
            bind_control_session(db)
            tenant = lookup_tenant(db, slug)
        except Exception:
            tenant = None
        finally:
            db.close()

        if tenant is None and not running_on_render() and slug == development_tenant():
            from src.app.tenancy.classification import CITYCHURCH_ID, CITYCHURCH_SLUG
            from uuid import UUID
            if slug == CITYCHURCH_SLUG:
                tenant = TenantContext(id=UUID(CITYCHURCH_ID), slug=slug, status="active")

        if tenant is None or tenant.status in {"suspended", "archived"}:
            await _send(send, 404, b'{"detail":"Tenant is unavailable"}')
            return
        if tenant.status == "pending_setup" and not path.startswith(PENDING_PREFIXES):
            await _send(send, 404, b'{"detail":"Tenant is unavailable"}')
            return
        if tenant.status not in {"pending_setup", "active"}:
            await _send(send, 404, b'{"detail":"Tenant is unavailable"}')
            return

        token = set_tenant(tenant)
        scope.setdefault("state", {})
        try:
            await self.app(scope, receive, send)
        finally:
            reset_tenant(token)


async def _send(send: Send, status: int, body: bytes, content_type: bytes = b"application/json"):
    await send({
        "type": "http.response.start",
        "status": status,
        "headers": [
            (b"content-type", content_type),
            (b"cache-control", b"no-store"),
            (b"content-length", str(len(body)).encode()),
        ],
    })
    await send({"type": "http.response.body", "body": body})
