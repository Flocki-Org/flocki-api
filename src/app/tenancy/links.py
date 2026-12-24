from __future__ import annotations

import os

from src.app.database import running_on_render
from src.app.tenancy.context import current_tenant


def tenant_link_origin() -> str | None:
    """Canonical church URL used in email, roster, invite, unsubscribe and activity links."""
    tenant = current_tenant()
    if tenant is None:
        return None
    return f"https://{tenant.slug}.flocki.cloud"


def tenant_web_origin() -> str | None:
    tenant = current_tenant()
    if tenant is None:
        return None
    if running_on_render():
        return tenant_link_origin()
    local = os.getenv("FLOCKI_DEV_WEB_ORIGIN", "http://localhost:3000").rstrip("/")
    return local or None


def allowed_browser_origins() -> set[str]:
    origins = set()
    tenant_origin = tenant_web_origin()
    if tenant_origin:
        origins.add(tenant_origin)
    link_origin = tenant_link_origin()
    if link_origin:
        origins.add(link_origin)
    if not running_on_render():
        origins.update({"http://localhost:3000", "http://127.0.0.1:3000"})
        extra = os.getenv("FLOCKI_CORS_ORIGINS", "")
        if extra:
            origins.update(part.strip() for part in extra.split(",") if part.strip() and part.strip() != "*")
    return origins


def invite_link(token: str, *, reset: bool = False) -> str | None:
    origin = tenant_link_origin()
    if not origin:
        return None
    mode = "&mode=reset" if reset else ""
    return f"{origin}/accept-invite#token={token}{mode}"
