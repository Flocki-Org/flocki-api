from __future__ import annotations

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.tenancy.context import TenantContext
from src.app.tenancy.models import Tenant
from src.app.tenancy.slugs import normalize_slug


def lookup_tenant(db: Session, slug: str | None) -> TenantContext | None:
    normalized = normalize_slug(slug)
    if not normalized:
        return None
    row = db.scalar(select(Tenant).where(Tenant.slug == normalized))
    if row is None:
        return None
    return TenantContext(id=row.id if isinstance(row.id, UUID) else UUID(str(row.id)), slug=row.slug, status=row.status)


def active_tenants(db: Session) -> list[TenantContext]:
    rows = db.scalars(select(Tenant).where(Tenant.status == "active").order_by(Tenant.slug)).all()
    return [
        TenantContext(id=row.id if isinstance(row.id, UUID) else UUID(str(row.id)), slug=row.slug, status=row.status)
        for row in rows
    ]
