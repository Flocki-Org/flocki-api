"""Tenant-bound SQLAlchemy sessions and PostgreSQL RLS settings."""

from __future__ import annotations

import logging

from sqlalchemy import event, text
from sqlalchemy.orm import Session, with_loader_criteria

from src.app.tenancy.classification import CONTROL_SETTING, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import current_tenant_id, in_control_plane

logger = logging.getLogger(__name__)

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
        _apply_connection_scope(connection)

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
            if tenant_id is not None and obj.tenant_id != tenant_id:
                raise TenantScopeError("Cannot update a row for another tenant")


def _apply_connection_scope(connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    tenant_id = current_tenant_id()
    control = "on" if in_control_plane() else ""
    connection.execute(
        text("SELECT set_config(:setting, :value, true)"),
        {"setting": TENANT_SETTING, "value": str(tenant_id) if tenant_id else ""},
    )
    connection.execute(
        text("SELECT set_config(:setting, :value, true)"),
        {"setting": CONTROL_SETTING, "value": control},
    )


def bind_request_session(session: Session) -> None:
    install_session_hooks()
    if session.get_bind().dialect.name != "postgresql":
        return
    bind = session.get_bind()
    if not _runtime_role_exists(bind):
        return
    session.execute(text(f"SET ROLE {RUNTIME_ROLE}"))
    _apply_connection_scope(session.connection())


def bind_control_session(session: Session) -> None:
    install_session_hooks()
    if session.get_bind().dialect.name != "postgresql":
        return
    session.execute(text("RESET ROLE"))
    session.execute(
        text("SELECT set_config(:setting, :value, true)"),
        {"setting": CONTROL_SETTING, "value": "on"},
    )


def _runtime_role_exists(bind) -> bool:
    try:
        with bind.connect() as connection:
            return bool(connection.scalar(
                text("SELECT 1 FROM pg_roles WHERE rolname = :role"),
                {"role": RUNTIME_ROLE},
            ))
    except Exception:
        logger.exception("Could not check runtime database role")
        return False


def reset_connection_scope(dbapi_connection) -> None:
    try:
        cursor = dbapi_connection.cursor()
        cursor.execute("RESET ROLE")
        cursor.execute("SELECT set_config(%s, '', false)", (TENANT_SETTING,))
        cursor.execute("SELECT set_config(%s, '', false)", (CONTROL_SETTING,))
        cursor.close()
        dbapi_connection.rollback()
    except Exception:
        logger.debug("Could not reset tenant session state", exc_info=True)
        try:
            dbapi_connection.rollback()
        except Exception:
            pass
