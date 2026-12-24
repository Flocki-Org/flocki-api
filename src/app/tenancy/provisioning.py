from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.tenancy.context import require_tenant
from src.app.tenancy.models import ProvisioningCredential, Tenant

TOKEN_TTL = timedelta(hours=24)
SETUP_TTL = timedelta(minutes=30)
MAX_ATTEMPTS = 8


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def hash_token(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def issue_token(db: Session, *, admin_email: str, created_by: str = "operator") -> str:
    tenant = require_tenant()
    registry = db.get(Tenant, tenant.id)
    if registry is None or registry.status != "pending_setup":
        raise HTTPException(409, "Tenant is not awaiting setup")
    raw = secrets.token_urlsafe(32)
    db.add(ProvisioningCredential(
        tenant_id=tenant.id,
        token_hash=hash_token(raw),
        admin_email=admin_email.strip().casefold(),
        expires_at=_now() + TOKEN_TTL,
        created_by=created_by,
    ))
    db.commit()
    return raw


def exchange_token(db: Session, *, token: str, email: str) -> tuple[str, str, datetime]:
    tenant = require_tenant()
    credential = _matching_credential(db, tenant.id, token, email)
    if credential is None:
        raise HTTPException(403, "Provisioning credential is invalid")
    session = secrets.token_urlsafe(32)
    credential.setup_session_hash = hash_token(session)
    credential.setup_session_expires_at = _now() + SETUP_TTL
    db.commit()
    return session, credential.admin_email, credential.setup_session_expires_at


def require_setup_session(db: Session, session_token: str, email: str | None = None) -> ProvisioningCredential:
    tenant = require_tenant()
    if not session_token:
        raise HTTPException(403, "Provisioning credential is invalid")
    credential = db.scalar(select(ProvisioningCredential).where(
        ProvisioningCredential.tenant_id == tenant.id,
        ProvisioningCredential.setup_session_hash == hash_token(session_token),
        ProvisioningCredential.consumed_at.is_(None),
    ).with_for_update())
    if (
        credential is None
        or credential.setup_session_expires_at is None
        or credential.setup_session_expires_at <= _now()
        or credential.expires_at <= _now()
    ):
        raise HTTPException(403, "Provisioning credential is invalid")
    if email and credential.admin_email != email.strip().casefold():
        raise HTTPException(403, "Provisioning credential is invalid")
    return credential


def consume(credential: ProvisioningCredential) -> None:
    credential.consumed_at = _now()
    credential.setup_session_hash = None
    credential.setup_session_expires_at = None


def _matching_credential(db: Session, tenant_id, token: str, email: str) -> ProvisioningCredential | None:
    now = _now()
    # A random unauthenticated request must not burn attempts for every token.
    # The 256-bit token is indexed by its digest; only that credential is locked.
    digest = hash_token(token)
    row = db.scalar(select(ProvisioningCredential).where(
        ProvisioningCredential.tenant_id == tenant_id,
        ProvisioningCredential.token_hash == digest,
        ProvisioningCredential.consumed_at.is_(None),
    ).with_for_update())
    if row is None:
        return None
    row.attempt_count = (row.attempt_count or 0) + 1
    row.last_attempt_at = now
    if (row.attempt_count > MAX_ATTEMPTS or row.expires_at <= now
            or not hmac.compare_digest(row.token_hash, digest)
            or row.admin_email != email.strip().casefold()):
        db.commit()
        return None
    # Keep the row locked until exchange_token writes the setup session and commits.
    return row
