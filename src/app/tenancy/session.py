"""Tenant-bound SQLAlchemy sessions and PostgreSQL RLS settings."""

from __future__ import annotations

from sqlalchemy import event, text
from sqlalchemy.orm import Session, with_loader_criteria

from src.app.tenancy.classification import CONTROL_ROLE, CONTROL_SETTING, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import current_tenant_id, in_control_plane

_INSTALLED = False


class TenantScopeError(RuntimeError):
    pass


def _is_tenant_mapped(cls) -> bool:
    table = getattr(cls, "__table__", None)
    return table is not None and "tenant_id" in table.c and table.name not in {
        "tenant_provisioning_credentials",
    }


def install_session_hooks() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True

    @event.listens_for(Session, "after_begin")
    def _apply_rls(session, transaction, connection):
        _apply_connection_scope(connection, session.info.get("flocki_scope"))

    @event.listens_for(Session, "do_orm_execute")
    def _scope_orm(execute_state):
        if not execute_state.is_select:
            return
        tenant_id = current_tenant_id()
        if tenant_id is None:
            return
        from src.app.database import Base

        for mapper in Base.registry.mappers:
            cls = mapper.class_
            if not _is_tenant_mapped(cls):
                continue
            execute_state.statement = execute_state.statement.options(
                with_loader_criteria(
                    cls,
                    lambda entity: entity.tenant_id == tenant_id,
                    include_aliases=True,
                )
            )

    @event.listens_for(Session, "before_flush")
    def _enforce_writes(session, flush_context, instances):
        tenant_id = current_tenant_id()
        for obj in session.new:
            if not hasattr(obj, "tenant_id"):
                continue
            table = getattr(obj, "__table__", None)
            if table is None or "tenant_id" not in table.c:
                continue
            if table.name == "tenant_provisioning_credentials":
                continue
            if tenant_id is None:
                raise TenantScopeError("Tenant context is required to write tenant data")
            current = getattr(obj, "tenant_id", None)
            if current is None:
                obj.tenant_id = tenant_id
            elif current != tenant_id:
                raise TenantScopeError("Cannot write a row for another tenant")
        for obj in session.dirty:
            if not hasattr(obj, "tenant_id"):
                continue
            table = getattr(obj, "__table__", None)
            if table is None or "tenant_id" not in table.c:
                continue
            if table.name == "tenant_provisioning_credentials":
                continue
            history = getattr(obj, "_sa_instance_state").attrs.tenant_id.history
            if history.has_changes():
                raise TenantScopeError("tenant_id cannot be changed")
            if tenant_id is None or obj.tenant_id != tenant_id:
                raise TenantScopeError("Cannot update a row for another tenant")
        for obj in session.deleted:
            if _is_tenant_mapped(type(obj)) and (tenant_id is None or obj.tenant_id != tenant_id):
                raise TenantScopeError("Cannot delete a row for another tenant")


def _apply_connection_scope(connection, mode=None) -> None:
    if connection.dialect.name != "postgresql":
        return
    tenant_id = current_tenant_id()
    control = "on" if in_control_plane() else ""
    if mode is not None:
        role, scoped_tenant = mode
        if scoped_tenant is not None and scoped_tenant != tenant_id:
            raise TenantScopeError("Tenant changed while database session was open")
        # Transaction-scoped role and settings are reinstalled after every commit.
        # A missing role or denied SET ROLE must raise; never fall back to owner.
        connection.execute(text(f"SET LOCAL ROLE {role}"))
        tenant_id = scoped_tenant
        control = "on" if role == CONTROL_ROLE else ""
    connection.execute(
        text("SELECT set_config(:setting, :value, true)"),
        {"setting": TENANT_SETTING, "value": str(tenant_id) if tenant_id else ""},
    )
    connection.execute(
        text("SELECT set_config(:setting, :value, true)"),
        {"setting": CONTROL_SETTING, "value": control},
    )


def _bind(session: Session, role: str, tenant_id) -> None:
    install_session_hooks()
    if session.get_bind().dialect.name != "postgresql":
        return
    mode = (role, tenant_id)
    if session.info.get("flocki_scope") not in (None, mode):
        raise TenantScopeError("Cannot rebind a database session")
    session.info["flocki_scope"] = mode
    # Force role/tenant initialization before any application work.
    session.connection()


def bind_request_session(session: Session) -> None:
    tenant_id = current_tenant_id()
    if tenant_id is None:
        raise TenantScopeError("Tenant context is required")
    _bind(session, RUNTIME_ROLE, tenant_id)


def bind_control_session(session: Session) -> None:
    _bind(session, CONTROL_ROLE, None)


def bind_setup_session(session: Session) -> None:
    """Atomic provisioning uses control credentials and tenant-scoped RLS."""
    tenant_id = current_tenant_id()
    if tenant_id is None:
        raise TenantScopeError("Tenant context is required")
    _bind(session, CONTROL_ROLE, tenant_id)


def reset_connection_scope(dbapi_connection) -> None:
    if dbapi_connection is None:
        return
    # A RESET rolled back by pool checkin would retain the old server state.
    # Clear persisted legacy role/settings in a separate committed transaction.
    dbapi_connection.rollback()
    with dbapi_connection.cursor() as cursor:
        cursor.execute("RESET ROLE")
        cursor.execute("SELECT set_config(%s, '', false)", (TENANT_SETTING,))
        cursor.execute("SELECT set_config(%s, '', false)", (CONTROL_SETTING,))
    dbapi_connection.commit()
