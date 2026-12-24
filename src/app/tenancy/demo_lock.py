"""Cross-process lock for demo requests and destructive rotation.

Hold the shared lock across the entire request or worker unit, including any
external media writes before the corresponding database transaction.
"""
from contextlib import contextmanager
import hashlib
from functools import lru_cache

from fastapi import HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool

from src.app.database import engine


def demo_lock_key(tenant_id) -> int:
    return int.from_bytes(hashlib.sha256(b"flocki.demo:" + tenant_id.bytes).digest()[:8], "big", signed=True)


@lru_cache(maxsize=1)
def _guard_engine():
    # A separate non-pooled connection avoids deadlocking the normal DB pool
    # when many HTTP requests hold the lock while acquiring request sessions.
    return create_engine(engine.url, poolclass=NullPool)


@contextmanager
def demo_request_guard(tenant):
    if not tenant.is_demo:
        yield
        return
    if engine.dialect.name != "postgresql":
        raise HTTPException(503, "Demo workspace unavailable")
    with _guard_engine().begin() as connection:
        connection.execute(text("SET LOCAL ROLE flocki_runtime"))
        acquired = connection.scalar(text("SELECT pg_try_advisory_xact_lock_shared(:key)"), {"key": demo_lock_key(tenant.id)})
        if not acquired:
            raise HTTPException(409, "Demo workspace is being reset")
        current = connection.execute(text(
            "SELECT id, slug, status, is_demo FROM public.tenants WHERE id = :id"
        ), {"id": tenant.id}).one_or_none()
        if not current or current.slug != tenant.slug or current.status != tenant.status or not current.is_demo or current.status not in {"active", "pending_setup"}:
            raise HTTPException(409, "Demo workspace has changed")
        yield
