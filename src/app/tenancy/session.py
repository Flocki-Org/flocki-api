"""Tenant-bound SQLAlchemy sessions and PostgreSQL RLS settings."""

from __future__ import annotations

from sqlalchemy import bindparam, event, text, true
from sqlalchemy.orm import Session, with_loader_criteria
from sqlalchemy.orm.interfaces import UserDefinedOption
from sqlalchemy.types import Uuid

from src.app.tenancy.classification import CONTROL_ROLE, CONTROL_SETTING, RUNTIME_ROLE, TENANT_SETTING
from src.app.tenancy.context import current_tenant, current_tenant_id, in_control_plane

_INSTALLED = False


class TenantScopeError(RuntimeError):
    pass


class _TenantCriteriaMarker(UserDefinedOption):
    """The associated tenant filter follows the same loader propagation path."""
    propagate_to_loaders = True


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
        markers = [
            option for option in execute_state.user_defined_options
            if isinstance(option, _TenantCriteriaMarker)
        ]
        if markers:
            if any(marker.payload != tenant_id for marker in markers):
                raise TenantScopeError("Tenant changed while loading scoped records")
            # selectin/lazy loaders can already contain the parent filter.
            return
        if tenant_id is None:
            return
        from src.app.database import _TenantDeclarative

        # All mapped tenant-owned classes inherit this mixin (including Slack
        # State with its explicit composite key). The three shared classes
        # are intentionally exempt, exactly as before. SQLAlchemy expands the
        # single criterion only where a mapped subject appears in a statement.
        # Propagate to joined, selectin and lazy loaders. A matching public
        # SQLAlchemy user-defined marker prevents adding an already-propagated
        # filter; independent relationship SELECTs without a marker still get it.
        # An explicit typed bind parameter remains cacheable even when the
        # base-class lambda analysis encounters an exempt shared model first.
        tenant_parameter = bindparam("_flocki_tenant_scope_id", value=tenant_id, type_=Uuid(as_uuid=True), unique=True)
        execute_state.statement = execute_state.statement.options(
            _TenantCriteriaMarker(tenant_id),
            with_loader_criteria(
                _TenantDeclarative,
                lambda entity: entity.tenant_id == tenant_parameter
                    if getattr(entity, "__tablename__", None) not in (
                        None, "tenant_provisioning_credentials", "tenants", "domain_event_types",
                        "telegram_integrations", "trello_board_registry", "trello_webhook_registrations"
                    ) else true(),
                include_aliases=True,
                propagate_to_loaders=True,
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
        tenant_id = scoped_tenant
        control = "on" if role == CONTROL_ROLE else ""
        # set_config('role', ..., true) is PostgreSQL's transaction-local role
        # setting. All three settings are installed in one round trip; failure
        # (including a missing/denied role) aborts the transaction before any
        # application query. Nothing persists past commit or rollback.
        connection.execute(
            text(
                "SELECT set_config('role', :role, true), "
                "set_config(:tenant_setting, :tenant, true), "
                "set_config(:control_setting, :control, true)"
            ),
            {"role": role, "tenant_setting": TENANT_SETTING,
             "tenant": str(tenant_id) if tenant_id else "",
             "control_setting": CONTROL_SETTING, "control": control},
        )
        # A demo-scoped transaction (including async worker transactions)
        # must hold the same shared lock the hard-wipe process takes exclusively.
        # Do not allow stale workers to bind after suspension or UUID rotation.
        context = current_tenant()
        if role == RUNTIME_ROLE and tenant_id is not None and context is not None and context.is_demo:
            from src.app.tenancy.demo_lock import demo_lock_key
            if not connection.scalar(text("SELECT pg_try_advisory_xact_lock_shared(:key)"),
                                     {"key": demo_lock_key(context.id)}):
                raise TenantScopeError("Demo workspace is being reset")
            available = connection.scalar(text(
                "SELECT 1 FROM public.tenants WHERE id = :id AND slug = :slug "
                "AND status = :status AND is_demo = true"
            ), {"id": str(context.id), "slug": context.slug, "status": context.status})
            if not available:
                raise TenantScopeError("Demo workspace has changed")
    else:
        # Unbound owner sessions are for schema setup and test/seed tooling.
        connection.execute(
            text(
                "SELECT set_config(:tenant_setting, :tenant, true), "
                "set_config(:control_setting, :control, true)"
            ),
            {"tenant_setting": TENANT_SETTING, "tenant": str(tenant_id) if tenant_id else "",
             "control_setting": CONTROL_SETTING, "control": control},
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


def bind_registry_session(session: Session) -> None:
    """Read shared registry without a tenant or control-plane privilege."""
    _bind(session, RUNTIME_ROLE, None)


def bind_control_session(session: Session) -> None:
    _bind(session, CONTROL_ROLE, None)


def bind_tenant_connection(connection) -> None:
    """Apply the same scope to a Core transaction used by a background job."""
    tenant_id = current_tenant_id()
    if tenant_id is None:
        raise TenantScopeError("Tenant context is required")
    _apply_connection_scope(connection, (RUNTIME_ROLE, tenant_id))


def bind_setup_session(session: Session) -> None:
    """Atomic provisioning uses control credentials and tenant-scoped RLS."""
    tenant_id = current_tenant_id()
    if tenant_id is None:
        raise TenantScopeError("Tenant context is required")
    _bind(session, CONTROL_ROLE, tenant_id)


def reset_connection_scope(dbapi_connection, *, batch_reset: bool = True) -> None:
    if dbapi_connection is None:
        return
    # A RESET rolled back by pool checkin would retain the old server state.
    # Clear persisted legacy role/settings in a separate committed transaction.
    dbapi_connection.rollback()
    with dbapi_connection.cursor() as cursor:
        # The sync engine uses psycopg2's parameterized simple-query protocol;
        # sequential RESET and clears share one server round trip. Preserve the
        # committed sanitization of deliberately persistent legacy state.
        clear = "SELECT set_config(%s, '', false), set_config(%s, '', false)"
        if batch_reset:
            cursor.execute("RESET ROLE; " + clear, (TENANT_SETTING, CONTROL_SETTING))
        else:
            # Drivers using server-side parameters may reject multiple SQL
            # commands; still combine the two clears safely.
            cursor.execute("RESET ROLE")
            cursor.execute(clear, (TENANT_SETTING, CONTROL_SETTING))
    dbapi_connection.commit()
