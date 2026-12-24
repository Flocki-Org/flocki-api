"""Platform operator provisioning; deliberately outside all church sessions."""

from __future__ import annotations

import os
from uuid import uuid4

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


class ProvisionedTenant(BaseModel):
    slug: str
    admin_email: str
    setup_url: str
    token: str
    expires_in_hours: int
    created: bool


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
                tenant = Tenant(id=uuid4(), slug=slug, status="pending_setup")
                db.add(tenant)
                db.flush()
            elif tenant.status != "pending_setup":
                raise HTTPException(409, "This subdomain is unavailable for setup")

            # The existing issuer stores only a digest and commits the new
            # registry row and setup credential together in a single transaction.
            with tenant_context(TenantContext(id=tenant.id, slug=slug, status="pending_setup")):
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
    )
