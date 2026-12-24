from __future__ import annotations

from uuid import UUID

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from src.app.tenancy.context import TenantContext
from src.app.tenancy.models import Tenant
from src.app.tenancy.slugs import normalize_slug


def lookup_tenant(db: Session, slug: str | None) -> TenantContext | None:
    normalized = normalize_slug(slug)
    if not normalized:
        return None
    row = db.execute(
        select(Tenant.id, Tenant.slug, Tenant.status, Tenant.is_demo).where(Tenant.slug == normalized)
    ).one_or_none()
    return _context(row)


def _context(row) -> TenantContext | None:
    if row is None:
        return None
    return TenantContext(id=row.id if isinstance(row.id, UUID) else UUID(str(row.id)), slug=row.slug, status=row.status, is_demo=row.is_demo)


def lookup_registered_tenant(db_engine, slug: str | None) -> TenantContext | None:
    """Resolve current registry state on every HTTP request; do not cache status.

    The sync production driver, psycopg2, supports sequential commands in one
    parameterized simple-query execution. Set the limited runtime role and
    clear both local settings *before* the registry SELECT; a failed role
    switch stops the remaining commands. Other drivers use the normal
    restricted session path instead.
    """
    normalized = normalize_slug(slug)
    if not normalized:
        return None
    if db_engine.dialect.name == "postgresql" and db_engine.dialect.driver == "psycopg2":
        with db_engine.connect() as connection:
            row = connection.execute(text(
                "SET LOCAL ROLE flocki_runtime; "
                "SELECT set_config('flocki.tenant_id', '', true), "
                "set_config('flocki.control_plane', '', true); "
                "SELECT id, slug, status, is_demo FROM public.tenants WHERE slug = :slug"
            ), {"slug": normalized}).one_or_none()
            return _context(row)
    from src.app.tenancy.session import bind_registry_session

    with Session(db_engine) as db:
        bind_registry_session(db)
        return lookup_tenant(db, normalized)


def active_tenants(db: Session) -> list[TenantContext]:
    rows = db.execute(
        select(Tenant.id, Tenant.slug, Tenant.status, Tenant.is_demo)
        .where(Tenant.status == "active").order_by(Tenant.slug)
    ).all()
    return [
        TenantContext(id=row.id if isinstance(row.id, UUID) else UUID(str(row.id)), slug=row.slug, status=row.status, is_demo=row.is_demo)
        for row in rows
    ]
