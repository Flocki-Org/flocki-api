from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, ForeignKey, Integer, String, Text, false
from sqlalchemy.types import Uuid

from src.app.database import Base
from src.app.tenancy.classification import STATUSES


def _utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


class Tenant(Base):
    __tablename__ = "tenants"

    id = Column(Uuid(as_uuid=True), primary_key=True, default=uuid4)
    slug = Column(String(63), nullable=False, unique=True)
    status = Column(String(20), nullable=False)
    is_demo = Column(Boolean, nullable=False, default=False, server_default=false())
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    updated_at = Column(DateTime, nullable=False, default=_utcnow, onupdate=_utcnow)

    __table_args__ = (
        CheckConstraint(
            "status IN ('pending_setup', 'active', 'suspended', 'archived')",
            name="ck_tenants_status",
        ),
        CheckConstraint(
            "slug = lower(slug)",
            name="ck_tenants_slug_lower",
        ),
    )


class ProvisioningCredential(Base):
    __tablename__ = "tenant_provisioning_credentials"

    id = Column(Integer, primary_key=True)
    tenant_id = Column(Uuid(as_uuid=True), ForeignKey("tenants.id"), nullable=False, index=True)
    token_hash = Column(String(64), nullable=False, unique=True)
    admin_email = Column(String(320), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime)
    created_at = Column(DateTime, nullable=False, default=_utcnow)
    created_by = Column(String(120), nullable=False, default="operator")
    attempt_count = Column(Integer, nullable=False, default=0)
    last_attempt_at = Column(DateTime)
    setup_session_hash = Column(String(64), unique=True)
    setup_session_expires_at = Column(DateTime)
    notes = Column(Text)
