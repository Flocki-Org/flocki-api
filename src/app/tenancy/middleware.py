"""ASGI middleware: gateway authentication, tenant resolution, lifecycle gates."""

from __future__ import annotations

import logging

from fastapi import HTTPException
from anyio import CancelScope, CapacityLimiter
from starlette.concurrency import run_in_threadpool

from starlette.types import ASGIApp, Receive, Scope, Send

from src.app.database import DEMO_GUARD_POOL_SIZE, engine, running_on_render
from src.app.tenancy.context import TenantContext, reset_tenant, set_tenant
from src.app.tenancy.gateway import (
    GATEWAY_HEADER,
    TENANT_HEADER,
    authenticate_gateway,
    development_tenant,
    request_is_healthcheck,
)
from src.app.tenancy.registry import lookup_registered_tenant
from src.app.tenancy.session import install_session_hooks
from src.app.tenancy.slugs import normalize_slug

logger = logging.getLogger(__name__)

PENDING_ENDPOINTS = frozenset({
    ("GET", "/tenant/bootstrap"),
    ("POST", "/tenant/setup/exchange"),
    ("POST", "/tenant/setup/logo"),
    ("POST", "/tenant/setup/complete"),
    ("POST", "/internal/provisioning/tokens"),
})
PUBLIC_FIXED = {
    ("GET", "/"): b"Flocki",
}


def _lookup_registered_tenant(slug: str) -> TenantContext | None:
    return lookup_registered_tenant(engine, slug)


class TenantGatewayMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app
        install_session_hooks()
        # Queue demo requests asynchronously before checking out any guard
        # connection, so waiting requests do not occupy the DB thread pool.
        self.demo_slots = CapacityLimiter(DEMO_GUARD_POOL_SIZE)

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        method = scope.get("method", "GET")
        path = scope.get("path", "")

        if request_is_healthcheck(method, path):
            # The app-wide authorization dependency otherwise opens a tenant
            # database session even for a public health check.
            await _send(send, 200, b'{"status":"ok"}')
            return

        if running_on_render() and path in {"/docs", "/redoc", "/openapi.json"}:
            await _send(send, 404, b'{"detail":"Not found"}')
            return

        # Never silently select one value from duplicate security headers.
        security_headers = {}
        for key, value in scope.get("headers", []):
            name = key.decode("latin-1").lower()
            if name not in {GATEWAY_HEADER, TENANT_HEADER}:
                continue
            if name in security_headers:
                await _send(send, 403, b'{"detail":"Forbidden"}')
                return
            try:
                security_headers[name] = value.decode("ascii")
            except UnicodeDecodeError:
                await _send(send, 403, b'{"detail":"Forbidden"}')
                return
        headers = security_headers
        if not authenticate_gateway(headers):
            await _send(send, 403, b'{"detail":"Forbidden"}')
            return

        # A narrowly scoped, tenant-less platform operator entry point.
        # The gateway must have authenticated, and tenant hosts cannot use it.
        # The mounted app authenticates the independent operator credential.
        if path == "/platform" or path.startswith("/platform/"):
            if (method, path) not in {
                ("POST", "/platform/provisioning/tokens"),
                ("POST", "/platform/demo/inspect"),
                ("POST", "/platform/demo/rotate"),
            } or TENANT_HEADER in headers:
                await _send(send, 404, b'{"detail":"Not found"}')
                return
            token = set_tenant(None)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_tenant(token)
            return

        # These transports cannot resolve a verified tenant yet. Do not open
        # a tenant session or accidentally re-enable them via a route change.
        if (method, path) in {
            ("POST", "/integrations/slack/deliver"),
            ("POST", "/notification-rules/email-feedback"),
        }:
            await _send(send, 404, b'{"detail":"Not found"}')
            return

        # Telegram resolves the church from the opaque integration id. The
        # router also checks the authenticated gateway's host-derived slug
        # against that registry row; payload tenant fields are never trusted.
        if method == "POST" and path.startswith("/webhooks/telegram/"):
            integration_id = path[len("/webhooks/telegram/"):]
            try:
                from uuid import UUID
                UUID(integration_id)
            except ValueError:
                await _send(send, 404, b'{"detail":"Not found"}')
                return
            token = set_tenant(None)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_tenant(token)
            return

        # Trello resolves the church from the opaque registration id. HEAD is
        # required when the webhook is created; POST carries the signed action.
        if method in {"HEAD", "POST"} and path.startswith("/webhooks/trello/"):
            registration_id = path[len("/webhooks/trello/"):]
            from src.app.trello.webhooks import parse_registration_id
            if parse_registration_id(registration_id) is None:
                await _send(send, 404, b'{"detail":"Not found"}')
                return
            token = set_tenant(None)
            try:
                await self.app(scope, receive, send)
            finally:
                reset_tenant(token)
            return

        if not running_on_render() and (method, path) in PUBLIC_FIXED and not headers.get(TENANT_HEADER) and not development_tenant():
            await _send(send, 200, PUBLIC_FIXED[(method, path)], content_type=b"text/plain; charset=utf-8")
            return

        raw_slug = headers.get(TENANT_HEADER) or development_tenant()
        if not raw_slug:
            await _send(send, 400, b'{"detail":"Tenant is required"}')
            return
        slug = normalize_slug(raw_slug)
        if slug is None or (running_on_render() and slug != raw_slug):
            await _send(send, 400, b'{"detail":"Tenant is invalid"}')
            return

        try:
            tenant = await run_in_threadpool(_lookup_registered_tenant, slug)
        except Exception as exc:
            if running_on_render():
                logger.warning("Tenant registry lookup failed (%s)", type(exc).__name__)
                await _send(send, 503, b'{"detail":"Tenant registry unavailable"}')
                return
            tenant = None

        if tenant is None and not running_on_render() and slug == development_tenant():
            from src.app.tenancy.classification import CITYCHURCH_ID, CITYCHURCH_SLUG
            from uuid import UUID
            if slug == CITYCHURCH_SLUG:
                tenant = TenantContext(id=UUID(CITYCHURCH_ID), slug=slug, status="active")

        if tenant is None or tenant.status in {"suspended", "archived"}:
            await _send(send, 404, b'{"detail":"Tenant is unavailable"}')
            return
        if tenant.status == "pending_setup" and (method, path) not in PENDING_ENDPOINTS:
            await _send(send, 404, b'{"detail":"Tenant is unavailable"}')
            return
        if tenant.status not in {"pending_setup", "active"}:
            await _send(send, 404, b'{"detail":"Tenant is unavailable"}')
            return

        # Demo pages remain usable, but no Slack OAuth, linking, or test
        # message can leave the demo workspace. Read-only status still works.
        if tenant.is_demo and (
            path.startswith("/integrations/slack") and (method != "GET" or path != "/integrations/slack")
            or path.startswith("/integrations/telegram") and (method != "GET" or path != "/integrations/telegram")
            or path.startswith("/integrations/trello") and (method != "GET" or path != "/integrations/trello")
            or path.startswith("/integrations/task-sync")
            or method == "POST" and path == "/notification-rules/templates/test"
        ):
            await _send(send, 409, b'{"detail":"External integrations are disabled in demo workspaces"}')
            return

        if tenant.is_demo:
            async with self.demo_slots:
                await self._serve_tenant(scope, receive, send, tenant)
        else:
            await self._serve_tenant(scope, receive, send, tenant)

    async def _serve_tenant(self, scope, receive, send, tenant):
        guard = None
        if tenant.is_demo:
            from src.app.tenancy.demo_lock import demo_request_guard
            guard = demo_request_guard(tenant)
            try:
                # Keep the request-wide shared lock even across DB commits and
                # uploads. A reset must wait/fail before removing any media.
                with CancelScope(shield=True):
                    await run_in_threadpool(guard.__enter__)
            except HTTPException as exc:
                import json
                await _send(send, exc.status_code, json.dumps({"detail": exc.detail}).encode())
                return
            except Exception as exc:
                logger.warning("Demo workspace guard failed (%s)", type(exc).__name__)
                await _send(send, 503, b'{"detail":"Demo workspace unavailable"}')
                return
        token = set_tenant(tenant)
        scope.setdefault("state", {})
        try:
            await self.app(scope, receive, send)
        finally:
            reset_tenant(token)
            if guard:
                with CancelScope(shield=True):
                    await run_in_threadpool(guard.__exit__, None, None, None)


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
