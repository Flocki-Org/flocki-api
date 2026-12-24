from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID

from src.app.tenancy.classification import CITYCHURCH_ID, CITYCHURCH_SLUG


@dataclass(frozen=True)
class TenantContext:
    id: UUID
    slug: str
    status: str
    is_demo: bool = False


_tenant: ContextVar[TenantContext | None] = ContextVar("flocki_tenant", default=None)
_control: ContextVar[bool] = ContextVar("flocki_control_plane", default=False)
_setup: ContextVar[bool] = ContextVar("flocki_setup_session", default=False)


def current_tenant() -> TenantContext | None:
    return _tenant.get()


def require_tenant() -> TenantContext:
    tenant = current_tenant()
    if tenant is None:
        raise RuntimeError("Tenant context is required")
    return tenant


def current_tenant_id() -> UUID | None:
    tenant = current_tenant()
    return tenant.id if tenant else None


def in_control_plane() -> bool:
    return _control.get()


def in_setup_session() -> bool:
    return _setup.get()


def set_tenant(tenant: TenantContext | None):
    return _tenant.set(tenant)


def reset_tenant(token) -> None:
    _tenant.reset(token)


@contextmanager
def tenant_context(tenant: TenantContext):
    token = _tenant.set(tenant)
    try:
        yield tenant
    finally:
        _tenant.reset(token)


@contextmanager
def control_plane():
    token = _control.set(True)
    try:
        yield
    finally:
        _control.reset(token)


@contextmanager
def setup_session():
    token = _setup.set(True)
    try:
        yield
    finally:
        _setup.reset(token)


def citychurch_context(status: str = "active") -> TenantContext:
    return TenantContext(id=UUID(CITYCHURCH_ID), slug=CITYCHURCH_SLUG, status=status)
