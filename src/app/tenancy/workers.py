from __future__ import annotations

import logging

from src.app.database import SessionLocal
from src.app.tenancy.context import tenant_context
from src.app.tenancy.registry import active_tenants
from src.app.tenancy.session import bind_control_session, bind_request_session

logger = logging.getLogger(__name__)


def list_active_tenants():
    db = SessionLocal()
    try:
        bind_control_session(db)
        return active_tenants(db)
    finally:
        db.close()


def for_each_active_tenant(handler, *, label: str) -> None:
    for tenant in list_active_tenants():
        try:
            with tenant_context(tenant):
                handler(tenant)
        except Exception:
            logger.exception("%s failed for tenant %s", label, tenant.slug)
