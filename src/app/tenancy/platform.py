"""Platform operator provisioning; deliberately outside all church sessions."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, EmailStr, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.app.database import SessionLocal
from src.app.tenancy.context import TenantContext, tenant_context
from src.app.tenancy.gateway import secrets_match
from src.app.tenancy.models import Tenant
from src.app.tenancy.provisioning import issue_token
from src.app.tenancy.session import bind_control_session
from src.app.tenancy.slugs import normalize_slug

# Mounted separately, so app-wide church authorization never opens an unscoped
# church session. The outer gateway middleware permits only the exact POST.
platform_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


class ProvisionTenant(BaseModel):
    slug: str = Field(min_length=1, max_length=63)
    admin_email: EmailStr
    is_demo: bool | None = None


class ProvisionedTenant(BaseModel):
    slug: str
    admin_email: str
    setup_url: str
    token: str
    expires_in_hours: int
    created: bool
    is_demo: bool
    tenant_id: str
    cleanup_state: str | None = None


class InspectDemo(BaseModel):
    slug: str = Field(min_length=1, max_length=63)


class RotateDemo(InspectDemo):
    expected_tenant_id: UUID
    admin_email: EmailStr
    confirmation: str = Field(min_length=1, max_length=63)
    keep_demo: bool


@platform_app.middleware("http")
async def prevent_caching(request: Request, call_next):
    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


def require_operator(request: Request):
    expected = os.getenv("FLOCKI_PROVISIONING_OPERATOR_SECRET", "")
    headers = request.headers.getlist("authorization")
    scheme, _, provided = (headers[0] if len(headers) == 1 else "").partition(" ")
    if scheme.casefold() != "bearer" or len(expected) < 32 or not secrets_match(provided.strip(), expected):
        raise HTTPException(403, "Forbidden", headers={"Cache-Control": "no-store"})

@platform_app.post("/provisioning/tokens", response_model=ProvisionedTenant, dependencies=[Depends(require_operator)])
def provision(payload: ProvisionTenant):
    slug = normalize_slug(payload.slug)
    if slug is None or slug != payload.slug:
        raise HTTPException(422, "Choose a lowercase church subdomain (letters, numbers and hyphens)")
    email = str(payload.admin_email).strip().casefold()

    with SessionLocal() as db:
        try:
            bind_control_session(db)
            tenant = db.scalar(select(Tenant).where(Tenant.slug == slug).with_for_update())
            created = tenant is None
            if created:
                tenant = Tenant(id=uuid4(), slug=slug, status="pending_setup", is_demo=bool(payload.is_demo))
                db.add(tenant)
                db.flush()
            elif tenant.status != "pending_setup":
                raise HTTPException(409, "This subdomain is unavailable for setup")
            elif payload.is_demo is not None and tenant.is_demo != payload.is_demo:
                raise HTTPException(409, "Existing workspace mode cannot be changed here; inspect the demo workspace to reset it")

            # The existing issuer stores only a digest and commits the new
            # registry row and setup credential together in a single transaction.
            tenant_id = str(tenant.id)
            is_demo = tenant.is_demo
            with tenant_context(TenantContext(id=tenant.id, slug=slug, status="pending_setup", is_demo=is_demo)):
                raw_token = issue_token(db, admin_email=email, created_by="platform-operator")
        except IntegrityError as exc:
            db.rollback()
            raise HTTPException(409, "This subdomain was registered concurrently; try again") from exc

    return ProvisionedTenant(
        slug=slug,
        admin_email=email,
        setup_url=f"https://{slug}.flocki.cloud/",
        token=raw_token,
        expires_in_hours=24,
        created=created,
        is_demo=is_demo,
        tenant_id=tenant_id,
    )


@platform_app.post("/demo/inspect", dependencies=[Depends(require_operator)])
def inspect_demo(payload: InspectDemo):
    slug = normalize_slug(payload.slug)
    if not slug or slug != payload.slug:
        raise HTTPException(422, "Choose a valid lowercase church subdomain")
    with SessionLocal() as db:
        bind_control_session(db)
        row = db.scalar(select(Tenant).where(Tenant.slug == slug))
        if not row:
            raise HTTPException(404, "Workspace not found")
        return dict(slug=row.slug, tenant_id=str(row.id), status=row.status, is_demo=row.is_demo)


@platform_app.post("/demo/rotate", response_model=ProvisionedTenant, dependencies=[Depends(require_operator)])
def rotate_demo(payload: RotateDemo):
    from src.app.tenancy.demo_purge import rotate_demo_tenant

    return rotate_demo_tenant(slug=payload.slug, expected_tenant_id=payload.expected_tenant_id,
                              admin_email=str(payload.admin_email), confirmation=payload.confirmation,
                              keep_demo=payload.keep_demo)
