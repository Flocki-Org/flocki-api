"""Idempotent tenant isolation migration for existing and fresh databases."""

from __future__ import annotations

import hashlib
import logging
import os
import shutil
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection, Engine

from src.app.tenancy.classification import (
    CITYCHURCH_ID,
    CITYCHURCH_SLUG,
    CONTROL_ROLE,
    MIDRAND_ID,
    MIDRAND_SLUG,
    RUNTIME_ROLE,
    SHARED_TABLES,
    SHARED_VIEWS,
    TENANT_SETTING,
    TENANT_TABLES,
)

logger = logging.getLogger(__name__)

# Business unique keys that were global and must become unique per tenant.
TENANT_UNIQUES = (
    ("users", "users_uc", ("tenant_id", "email")),
    ("users", "person_id_uc", ("tenant_id", "person_id")),
    ("access_roles", "access_roles_key_key", ("tenant_id", "key")),
    ("access_roles", "access_roles_name_key_key", ("tenant_id", "name_key")),
    ("ministries", "ix_departments_ministry_key", ("tenant_id", "ministry_key")),
    ("app_roles", "ux_app_roles_name", ("tenant_id", "name")),
    ("event_types", "ux_event_types_name", ("tenant_id", "name")),
    ("event_types", "ux_event_types_seed_key", ("tenant_id", "seed_key")),
    ("named_service_templates", "named_service_templates_name_key_key", ("tenant_id", "name_key")),
    ("group_categories", "ux_group_categories_name", ("tenant_id", "name")),
    ("group_roles", "ux_group_roles_name", ("tenant_id", "name")),
    ("group_roles", "group_roles_designation_key", ("tenant_id", "designation")),
    ("people_categories", "ux_people_categories_name", ("tenant_id", "name")),
    ("service_types", "ux_service_types_name", ("tenant_id", "name")),
    ("reference_values", "ux_reference_domain_value", ("tenant_id", "domain", "value")),
    ("custom_field_definitions", "ux_custom_field_entity_name", ("tenant_id", "entity_type", "name")),
    ("songs", "songs_code_uc", ("tenant_id", "code")),
    ("authors", "authors_name_uc", ("tenant_id", "name")),
    ("sermon_series", "sermon_series_name_key_key", ("tenant_id", "name_key")),
    ("notification_email_templates", "notification_email_templates_name_key", ("tenant_id", "name")),
    ("church", "ux_church_tenant", ("tenant_id",)),
    ("church_website", "ux_church_website_tenant", ("tenant_id",)),
)


def apply_tenant_isolation(connection: Connection) -> None:
    dialect = connection.dialect.name
    _ensure_registry(connection)
    _seed_registry(connection)
    tables = _tenant_tables(connection)
    citychurch = CITYCHURCH_ID
    for schema, table in tables:
        _add_tenant_column(connection, schema, table, citychurch)
    if dialect == "postgresql":
        _postgres_constraints(connection, tables)
        # Existing rows belong to CityChurch. Perform the one-time maintenance
        # before FORCE RLS; a non-superuser owner would otherwise see no rows.
        _invalidate_legacy_credentials(connection)
        _migrate_local_media(connection)
        _postgres_roles_and_rls(connection, tables)
        apply_telegram_isolation(connection)
        apply_trello_isolation(connection)
    elif dialect == "sqlite":
        _sqlite_backfill(connection, tables, citychurch)


def apply_telegram_isolation(connection: Connection) -> None:
    """Install RLS for Telegram tenant tables and the shared webhook registry.

    Do not re-run the full tenant isolation installer here. That path deletes
    browser sessions and is unsafe on an already isolated database.
    """
    if connection.dialect.name != "postgresql":
        return
    tables = [item for item in _tenant_tables(connection) if item[1] in {
        "telegram_config", "telegram_updates", "telegram_person_links",
        "telegram_challenges", "telegram_group_maps", "telegram_interactions",
    }]
    if tables:
        for schema, table in tables:
            _add_tenant_column(connection, schema, table, CITYCHURCH_ID)
        _postgres_constraints(connection, tables)
        _install_telegram_tenant_rls(connection, tables)
        if inspect(connection).has_table("telegram_group_maps"):
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ux_telegram_group_maps_destination "
                "ON telegram_group_maps (tenant_id, group_id, chat_id, COALESCE(thread_id, 0)) "
                "WHERE state = 'active'"
            ))
    _repair_tenant_role_grants(connection)
    _repair_tenant_policies(connection)
    if not inspect(connection).has_table("telegram_integrations"):
        return
    connection.execute(text(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON telegram_integrations TO {RUNTIME_ROLE}, {CONTROL_ROLE}"
    ))
    if not _constraint_exists(connection, "public", "telegram_integrations", "fk_telegram_integrations_tenant"):
        connection.execute(text(
            "ALTER TABLE telegram_integrations ADD CONSTRAINT fk_telegram_integrations_tenant "
            "FOREIGN KEY (tenant_id) REFERENCES tenants(id)"
        ))
    connection.execute(text("ALTER TABLE telegram_integrations ENABLE ROW LEVEL SECURITY"))
    connection.execute(text("ALTER TABLE telegram_integrations FORCE ROW LEVEL SECURITY"))
    connection.execute(text("DROP POLICY IF EXISTS telegram_integrations_runtime_select ON telegram_integrations"))
    connection.execute(text(
        f"CREATE POLICY telegram_integrations_runtime_select ON telegram_integrations "
        f"FOR SELECT TO {RUNTIME_ROLE} USING (true)"
    ))
    connection.execute(text("DROP POLICY IF EXISTS telegram_integrations_runtime_write ON telegram_integrations"))
    connection.execute(text(
        f"""
        CREATE POLICY telegram_integrations_runtime_write ON telegram_integrations
        FOR ALL TO {RUNTIME_ROLE}
        USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
        WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
        """
    ))
    connection.execute(text("DROP POLICY IF EXISTS telegram_integrations_control ON telegram_integrations"))
    connection.execute(text(
        f"CREATE POLICY telegram_integrations_control ON telegram_integrations "
        f"FOR ALL TO {CONTROL_ROLE} USING (true) WITH CHECK (true)"
    ))
    connection.execute(text("DROP POLICY IF EXISTS telegram_integrations_owner ON telegram_integrations"))
    connection.execute(text(
        f"""
        CREATE POLICY telegram_integrations_owner ON telegram_integrations
        FOR ALL TO CURRENT_USER
        USING (true) WITH CHECK (true)
        """
    ))
    connection.execute(text("REVOKE ALL ON telegram_integrations FROM PUBLIC"))


def _install_telegram_tenant_rls(connection: Connection, tables: list[tuple[str, str]]) -> None:
    connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))
    for schema, table in tables:
        qualified = _qualified(connection, schema, table)
        connection.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {qualified} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))
        connection.execute(text(f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY"))
        connection.execute(text(f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY"))
        policy = f"tenant_isolation_{table}"[:63]
        connection.execute(text(f"DROP POLICY IF EXISTS {policy} ON {qualified}"))
        connection.execute(text(
            f"""
            CREATE POLICY {policy} ON {qualified}
            FOR ALL TO {RUNTIME_ROLE}, {CONTROL_ROLE}
            USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            """
        ))
        owner_policy = f"tenant_isolation_owner_{table}"[:63]
        connection.execute(text(f"DROP POLICY IF EXISTS {owner_policy} ON {qualified}"))
        connection.execute(text(
            f"""
            CREATE POLICY {owner_policy} ON {qualified}
            FOR ALL TO CURRENT_USER
            USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            """
        ))
        sequence = f"{table}_id_seq"
        if inspect(connection).has_sequence(sequence) if hasattr(inspect(connection), "has_sequence") else True:
            connection.execute(text(
                f"GRANT USAGE, SELECT ON SEQUENCE {sequence} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"
            ))


def _repair_tenant_policies(connection: Connection) -> None:
    """Keep control-plane setup able to read tenant rows under FORCE RLS."""
    for schema, table in _tenant_tables(connection):
        qualified = _qualified(connection, schema, table)
        policy = f"tenant_isolation_{table}"[:63]
        connection.execute(text(f"DROP POLICY IF EXISTS {policy} ON {qualified}"))
        connection.execute(text(
            f"""
            CREATE POLICY {policy} ON {qualified}
            FOR ALL TO {RUNTIME_ROLE}, {CONTROL_ROLE}
            USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            """
        ))


def _repair_tenant_role_grants(connection: Connection) -> None:
    """Restore runtime/control grants if a partial installer left them incomplete."""
    for schema, table in _tenant_tables(connection):
        qualified = _qualified(connection, schema, table)
        if schema == "flocki_lyrics":
            connection.execute(text(f"GRANT USAGE ON SCHEMA flocki_lyrics TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))
        connection.execute(text(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {qualified} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"
        ))
    sequences = connection.execute(text(
        "SELECT sequence_schema, sequence_name FROM information_schema.sequences "
        "WHERE sequence_schema IN ('public', 'flocki_lyrics')"
    ))
    for schema, name in sequences:
        if name == "tenant_provisioning_credentials_id_seq":
            continue
        qualified = _qualified(connection, schema, name)
        connection.execute(text(
            f"GRANT USAGE, SELECT ON SEQUENCE {qualified} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"
        ))


def _ensure_registry(connection: Connection) -> None:
    from src.app.tenancy.models import ProvisioningCredential, Tenant

    Tenant.__table__.create(bind=connection, checkfirst=True)
    ProvisioningCredential.__table__.create(bind=connection, checkfirst=True)


def _seed_registry(connection: Connection) -> None:
    existing = {
        row[0]
        for row in connection.execute(text("SELECT slug FROM tenants"))
    }
    if CITYCHURCH_SLUG not in existing:
        connection.execute(
            text(
                "INSERT INTO tenants (id, slug, status, created_at, updated_at) "
                "VALUES (:id, :slug, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": CITYCHURCH_ID, "slug": CITYCHURCH_SLUG},
        )
    if MIDRAND_SLUG not in existing:
        connection.execute(
            text(
                "INSERT INTO tenants (id, slug, status, created_at, updated_at) "
                "VALUES (:id, :slug, 'pending_setup', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            ),
            {"id": MIDRAND_ID, "slug": MIDRAND_SLUG},
        )


def _tenant_tables(connection: Connection) -> list[tuple[str, str]]:
    inspector = inspect(connection)
    found = []
    schemas = ["public"] if connection.dialect.name == "postgresql" else [None]
    if connection.dialect.name == "postgresql":
        schemas.append("flocki_lyrics")
    for schema in schemas:
        names = inspector.get_table_names(schema=schema) if schema else inspector.get_table_names()
        for name in names:
            if name in SHARED_TABLES or name in SHARED_VIEWS:
                continue
            if name in TENANT_TABLES:
                found.append((schema or "public", name))
    return found


def _qualified(connection: Connection, schema: str, table: str) -> str:
    quote = connection.dialect.identifier_preparer.quote_identifier
    if connection.dialect.name == "postgresql" and schema and schema != "public":
        return f"{quote(schema)}.{quote(table)}"
    return quote(table)


def _add_tenant_column(connection: Connection, schema: str, table: str, citychurch: str) -> None:
    inspector = inspect(connection)
    columns = {column["name"] for column in inspector.get_columns(table, schema=None if schema == "public" else schema)}
    qualified = _qualified(connection, schema, table)
    if "tenant_id" not in columns:
        coltype = "UUID" if connection.dialect.name == "postgresql" else "CHAR(36)"
        connection.execute(text(f"ALTER TABLE {qualified} ADD COLUMN tenant_id {coltype}"))
    connection.execute(
        text(f"UPDATE {qualified} SET tenant_id = :tenant WHERE tenant_id IS NULL"),
        {"tenant": citychurch},
    )
    leftover = connection.scalar(text(f"SELECT COUNT(*) FROM {qualified} WHERE tenant_id IS NULL"))
    if leftover:
        raise RuntimeError(f"{qualified} still has rows without tenant_id")


def _sqlite_backfill(connection: Connection, tables, citychurch: str) -> None:
    return


def _postgres_constraints(connection: Connection, tables: list[tuple[str, str]]) -> None:
    for schema, table in tables:
        qualified = _qualified(connection, schema, table)
        connection.execute(text(f"ALTER TABLE {qualified} ALTER COLUMN tenant_id SET NOT NULL"))
        connection.execute(text(
            f"ALTER TABLE {qualified} ALTER COLUMN tenant_id "
            f"SET DEFAULT NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid"
        ))
        fk_name = f"fk_{table}_tenant"
        if not _constraint_exists(connection, schema, table, fk_name):
            connection.execute(text(
                f"ALTER TABLE {qualified} ADD CONSTRAINT {fk_name} "
                f"FOREIGN KEY (tenant_id) REFERENCES tenants(id)"
            ))
        _ensure_parent_unique(connection, schema, table)
        connection.execute(text(
            f"CREATE INDEX IF NOT EXISTS ix_{table}_tenant_id ON {qualified} (tenant_id)"
        ))
    _replace_business_uniques(connection)
    _composite_foreign_keys(connection, tables)
    _slack_state_primary_key(connection)


def _ensure_parent_unique(connection: Connection, schema: str, table: str) -> None:
    inspector = inspect(connection)
    schema_arg = None if schema == "public" else schema
    columns = [column["name"] for column in inspector.get_columns(table, schema=schema_arg)]
    pk = inspector.get_pk_constraint(table, schema=schema_arg).get("constrained_columns") or []
    qualified = _qualified(connection, schema, table)
    if "id" in columns:
        name = f"ux_{table}_tenant_id"
        if not _index_exists(connection, schema, name) and not _constraint_exists(connection, schema, table, name):
            connection.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {qualified} (tenant_id, id)"
            ))
        return
    if pk:
        cols = ", ".join(["tenant_id", *pk])
        name = f"ux_{table}_tenant_pk"
        connection.execute(text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {name} ON {qualified} ({cols})"
        ))


def replace_business_uniques(connection: Connection) -> None:
    if connection.dialect.name != "postgresql":
        return
    _replace_business_uniques(connection)


def _replace_business_uniques(connection: Connection) -> None:
    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    for table, old_name, columns in TENANT_UNIQUES:
        if table not in existing_tables:
            continue
        _drop_unique(connection, table, old_name)
        new_name = f"ux_{table}_" + "_".join(columns)
        cols = ", ".join(columns)
        connection.execute(text(
            f"CREATE UNIQUE INDEX IF NOT EXISTS {new_name} ON {table} ({cols})"
        ))
    # Drop leftover unique indexes/constraints that still ignore tenant_id.
    inspector = inspect(connection)
    for table, old_name, columns in TENANT_UNIQUES:
        if table not in existing_tables:
            continue
        old_columns = list(columns[1:] if columns[:1] == ("tenant_id",) else columns)
        if not old_columns:
            continue
        new_name = f"ux_{table}_" + "_".join(columns)
        for index in inspector.get_indexes(table):
            names = index.get("column_names") or []
            if index.get("unique") and names == old_columns and index.get("name") not in {None, new_name}:
                _drop_unique(connection, table, index["name"])
        for constraint in inspector.get_unique_constraints(table):
            names = constraint.get("column_names") or []
            if names == old_columns and constraint.get("name") not in {None, new_name}:
                _drop_unique(connection, table, constraint["name"])


def _composite_foreign_keys(connection: Connection, tables: list[tuple[str, str]]) -> None:
    tenant_names = {table for _, table in tables}
    rows = connection.execute(text(
        """
        SELECT
            nsp.nspname AS schema,
            rel.relname AS table,
            con.conname AS name,
            ARRAY(
                SELECT att.attname
                FROM unnest(con.conkey) WITH ORDINALITY AS cols(attnum, ord)
                JOIN pg_attribute att ON att.attrelid = con.conrelid AND att.attnum = cols.attnum
                ORDER BY cols.ord
            ) AS columns,
            fnsp.nspname AS ref_schema,
            frel.relname AS ref_table,
            ARRAY(
                SELECT att.attname
                FROM unnest(con.confkey) WITH ORDINALITY AS cols(attnum, ord)
                JOIN pg_attribute att ON att.attrelid = con.confrelid AND att.attnum = cols.attnum
                ORDER BY cols.ord
            ) AS ref_columns,
            con.confdeltype AS on_delete,
            con.confupdtype AS on_update
        FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        JOIN pg_class frel ON frel.oid = con.confrelid
        JOIN pg_namespace fnsp ON fnsp.oid = frel.relnamespace
        WHERE con.contype = 'f'
          AND nsp.nspname IN ('public', 'flocki_lyrics')
        """
    )).mappings()
    delete_map = {"a": "NO ACTION", "r": "RESTRICT", "c": "CASCADE", "n": "SET NULL", "d": "SET DEFAULT"}
    for row in rows:
        table = row["table"]
        ref_table = row["ref_table"]
        if table not in tenant_names or ref_table not in tenant_names:
            continue
        columns = list(row["columns"])
        ref_columns = list(row["ref_columns"])
        if columns[:1] == ["tenant_id"]:
            continue
        # Long generated constraint names previously collided after truncation,
        # silently leaving the second FK globally scoped. Include a digest of
        # its full identity; a name collision must not skip protection.
        identity = "|".join([row["schema"], table, row["name"], row["ref_schema"], ref_table, *columns, *ref_columns])
        suffix = hashlib.sha256(identity.encode()).hexdigest()[:16]
        new_name = f"fk_{table[:30]}_{suffix}_tenant"
        if _constraint_exists(connection, row["schema"], table, new_name):
            raise RuntimeError("Unexpected composite foreign key name collision")
        qualified = _qualified(connection, row["schema"], table)
        ref_qualified = _qualified(connection, row["ref_schema"], ref_table)
        child_cols = ", ".join(["tenant_id", *columns])
        parent_cols = ", ".join(["tenant_id", *ref_columns])
        # Reuse the existing tenant-leading unique index/constraint whenever
        # possible. A hashed name avoids identifier truncation collisions without
        # creating a redundant index for every repaired reference.
        expected_columns = ["tenant_id", *ref_columns]
        catalog = inspect(connection)
        ref_schema = row["ref_schema"]
        existing_indexes = catalog.get_indexes(ref_table, schema=ref_schema)
        has_parent_unique = any(
            index.get("unique") and index.get("column_names") == expected_columns
            and not (index.get("dialect_options") or {}).get("postgresql_where")
            for index in existing_indexes
        ) or catalog.get_pk_constraint(ref_table, schema=ref_schema).get("constrained_columns") == expected_columns
        if not has_parent_unique:
            parent_suffix = hashlib.sha256("|".join([ref_schema, ref_table, *ref_columns]).encode()).hexdigest()[:16]
            parent_unique = f"ux_{ref_table[:30]}_{parent_suffix}_tenant"
            connection.execute(text(
                f"CREATE UNIQUE INDEX IF NOT EXISTS {parent_unique} ON {ref_qualified} ({parent_cols})"
            ))
        on_delete = delete_map.get(row["on_delete"], "NO ACTION")
        if on_delete in {"SET NULL", "SET DEFAULT"}:
            # PostgreSQL 15+: clearing an optional relationship must not clear
            # the nonnullable tenant_id of the remaining row.
            on_delete += f" ({', '.join(columns)})"
        on_update = delete_map.get(row["on_update"], "NO ACTION")
        connection.execute(text(f"ALTER TABLE {qualified} DROP CONSTRAINT {row['name']}"))
        connection.execute(text(
            f"ALTER TABLE {qualified} ADD CONSTRAINT {new_name} "
            f"FOREIGN KEY ({child_cols}) REFERENCES {ref_qualified} ({parent_cols}) "
            f"ON DELETE {on_delete} ON UPDATE {on_update}"
        ))


def _slack_state_primary_key(connection: Connection) -> None:
    inspector = inspect(connection)
    if "slack_state" not in inspector.get_table_names():
        return
    pk = inspector.get_pk_constraint("slack_state").get("constrained_columns") or []
    if pk == ["tenant_id", "key"] or pk == ["key", "tenant_id"]:
        return
    pk_name = inspector.get_pk_constraint("slack_state").get("name") or "slack_state_pkey"
    connection.execute(text(f"ALTER TABLE slack_state DROP CONSTRAINT {pk_name}"))
    connection.execute(text("ALTER TABLE slack_state ADD PRIMARY KEY (tenant_id, key)"))


def _postgres_roles_and_rls(connection: Connection, tables: list[tuple[str, str]]) -> None:
    can_create = connection.scalar(text(
        "SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname = current_user"
    ))
    if not can_create:
        raise RuntimeError("Database owner cannot create restricted roles; tenant isolation cannot be installed.")
    for role, extras in (
        (RUNTIME_ROLE, "NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS"),
        (CONTROL_ROLE, "NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOBYPASSRLS"),
    ):
        exists = connection.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": role})
        if not exists:
            connection.execute(text(f"CREATE ROLE {role} {extras}"))
        unsafe = connection.scalar(text(
            "SELECT rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolcanlogin "
            "FROM pg_roles WHERE rolname = :role"
        ), {"role": role})
        if unsafe:
            raise RuntimeError(f"Unsafe database role attributes: {role}")
        connection.execute(text(f"GRANT {role} TO CURRENT_USER"))

    connection.execute(text(f"GRANT USAGE ON SCHEMA public TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))
    connection.execute(text(
        f"GRANT SELECT ON tenants TO {RUNTIME_ROLE}"
    ))
    connection.execute(text(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON tenants, tenant_provisioning_credentials TO {CONTROL_ROLE}"
    ))
    connection.execute(text(
        f"REVOKE ALL ON tenant_provisioning_credentials FROM {RUNTIME_ROLE}"
    ))
    if inspect(connection).has_table("domain_event_types"):
        connection.execute(text(f"GRANT SELECT ON domain_event_types TO {RUNTIME_ROLE}"))
    if inspect(connection).has_table("schema_migrations"):
        connection.execute(text(f"REVOKE ALL ON schema_migrations FROM {RUNTIME_ROLE}"))

    for schema, table in tables:
        qualified = _qualified(connection, schema, table)
        if schema == "flocki_lyrics":
            connection.execute(text(f"GRANT USAGE ON SCHEMA flocki_lyrics TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))
        connection.execute(text(f"GRANT SELECT, INSERT, UPDATE, DELETE ON {qualified} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))
        connection.execute(text(f"ALTER TABLE {qualified} ENABLE ROW LEVEL SECURITY"))
        connection.execute(text(f"ALTER TABLE {qualified} FORCE ROW LEVEL SECURITY"))
        policy = f"tenant_isolation_{table}"[:63]
        connection.execute(text(f"DROP POLICY IF EXISTS {policy} ON {qualified}"))
        connection.execute(text(
            f"""
            CREATE POLICY {policy} ON {qualified}
            FOR ALL TO {RUNTIME_ROLE}, {CONTROL_ROLE}
            USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            """
        ))
        # Table owner is also subject to FORCE RLS; keep a matching owner policy.
        owner_policy = f"tenant_isolation_owner_{table}"[:63]
        connection.execute(text(f"DROP POLICY IF EXISTS {owner_policy} ON {qualified}"))
        connection.execute(text(
            f"""
            CREATE POLICY {owner_policy} ON {qualified}
            FOR ALL TO CURRENT_USER
            USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            """
        ))

    for view in SHARED_VIEWS:
        if view in inspect(connection).get_view_names():
            connection.execute(text(f"REVOKE ALL ON {view} FROM {RUNTIME_ROLE}"))

    connection.execute(text(
        "ALTER TABLE tenant_provisioning_credentials ENABLE ROW LEVEL SECURITY"
    ))
    connection.execute(text(
        "ALTER TABLE tenant_provisioning_credentials FORCE ROW LEVEL SECURITY"
    ))
    connection.execute(text("DROP POLICY IF EXISTS provisioning_control ON tenant_provisioning_credentials"))
    connection.execute(text(
        f"""
        CREATE POLICY provisioning_control ON tenant_provisioning_credentials
        FOR ALL TO {CONTROL_ROLE}
        USING (true) WITH CHECK (true)
        """
    ))
    connection.execute(text("DROP POLICY IF EXISTS provisioning_owner ON tenant_provisioning_credentials"))
    connection.execute(text(
        """
        CREATE POLICY provisioning_owner ON tenant_provisioning_credentials
        FOR ALL TO CURRENT_USER
        USING (true) WITH CHECK (true)
        """
    ))
    connection.execute(text("REVOKE ALL ON tenant_provisioning_credentials FROM PUBLIC"))
    connection.execute(text("REVOKE ALL ON tenants FROM PUBLIC"))
    connection.execute(text(f"GRANT SELECT ON tenants TO {RUNTIME_ROLE}"))
    sequences = connection.execute(text(
        "SELECT sequence_schema, sequence_name FROM information_schema.sequences "
        "WHERE sequence_schema IN ('public', 'flocki_lyrics')"
    ))
    for schema, name in sequences:
        qualified = _qualified(connection, schema, name)
        if name == "tenant_provisioning_credentials_id_seq":
            connection.execute(text(f"GRANT USAGE, SELECT ON SEQUENCE {qualified} TO {CONTROL_ROLE}"))
        else:
            connection.execute(text(f"GRANT USAGE, SELECT ON SEQUENCE {qualified} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"))


def apply_shared_registry_rls(connection: Connection) -> None:
    """Keep shared catalogue and registry usable when managed PostgreSQL enables RLS.

    These are application-internal shared tables, not tenant data. Tenant rows
    are resolved via the registry before entering a tenant context. The runtime
    role can read both shared tables; only control-plane sessions may change the
    registry. Permissions are still bounded by the existing SQL table grants.
    """
    if connection.dialect.name != "postgresql":
        return
    connection.execute(text("ALTER TABLE public.tenants ENABLE ROW LEVEL SECURITY"))
    connection.execute(text("ALTER TABLE public.domain_event_types ENABLE ROW LEVEL SECURITY"))
    # Managed databases can enable RLS automatically when a table is created.
    # Recreate our named policies in the migration transaction; this also
    # reconciles databases that received the equivalent live repair.
    connection.execute(text("DROP POLICY IF EXISTS flocki_tenants_runtime_select ON public.tenants"))
    connection.execute(text(
        "CREATE POLICY flocki_tenants_runtime_select ON public.tenants "
        "FOR SELECT TO flocki_runtime USING (true)"
    ))
    connection.execute(text("DROP POLICY IF EXISTS flocki_tenants_control_access ON public.tenants"))
    connection.execute(text(
        "CREATE POLICY flocki_tenants_control_access ON public.tenants "
        "FOR ALL TO flocki_control USING (true) WITH CHECK (true)"
    ))
    connection.execute(text(
        "DROP POLICY IF EXISTS flocki_domain_event_types_runtime_select ON public.domain_event_types"
    ))
    connection.execute(text(
        "CREATE POLICY flocki_domain_event_types_runtime_select ON public.domain_event_types "
        "FOR SELECT TO flocki_runtime USING (true)"
    ))


def _invalidate_legacy_credentials(connection: Connection) -> None:
    tables = set(inspect(connection).get_table_names())
    if "browser_sessions" in tables:
        connection.execute(text("DELETE FROM browser_sessions"))
    if "account_links" in tables:
        connection.execute(text(
            "UPDATE account_links SET cancelled_at = CURRENT_TIMESTAMP "
            "WHERE consumed_at IS NULL AND cancelled_at IS NULL"
        ))


def _seed_citychurch(connection: Connection) -> None:
    from sqlalchemy.orm import Session

    from src.app.seed import ReferenceSeed
    from src.app.tenancy.context import TenantContext, tenant_context

    tenant = TenantContext(id=UUID(CITYCHURCH_ID), slug=CITYCHURCH_SLUG, status="active")
    with tenant_context(tenant):
        session = Session(bind=connection)
        try:
            connection.execute(
                text("SELECT set_config(:setting, :value, true)"),
                {"setting": TENANT_SETTING, "value": CITYCHURCH_ID},
            )
            ReferenceSeed(db=session).seed()
        finally:
            session.close()


def _migrate_local_media(connection: Connection) -> None:
    from src.app.config import settings

    if "media_items" not in inspect(connection).get_table_names():
        return
    base = Path(settings.flocki_media_base_path).resolve()
    tenant_dir = base / CITYCHURCH_ID
    rows = connection.execute(text(
        "SELECT id, store, address, filename FROM media_items WHERE tenant_id = :tenant"
    ), {"tenant": CITYCHURCH_ID}).mappings()
    for row in rows:
        if row["store"] == "local" and row["address"]:
            source = Path(row["address"])
            try:
                resolved = source.resolve()
            except OSError:
                continue
            # Legacy uploads were random files directly beneath the media
            # base. Never import another tenant's directory or an external path.
            if source.is_symlink() or resolved.parent != base or not resolved.is_file():
                continue
            try:
                tenant_dir.mkdir(parents=True, exist_ok=True)
                if tenant_dir.resolve() != tenant_dir:
                    raise OSError("Invalid tenant storage directory")
                target = _copy_verified_legacy_media(resolved, tenant_dir, row["id"])
            except OSError:
                # Keep the original pointer and file; CityChurch legacy reads
                # remain supported. Never log private file paths.
                logger.warning("Legacy tenant media copy deferred")
                continue
            connection.execute(
                text("UPDATE media_items SET address = :address WHERE id = :id"),
                {"address": str(target), "id": row["id"]},
            )
        # Existing S3 objects stay readable for CityChurch until a verified copy
        # into the tenant prefix is completed. New uploads always use the prefix.



def _media_digest(path: Path) -> bytes:
    with path.open("rb") as media:
        return hashlib.file_digest(media, "sha256").digest()


def _copy_verified_legacy_media(source: Path, tenant_dir: Path, media_id: int) -> Path:
    """Keep the pre-migration source intact even if the DB transaction rolls back."""
    expected = _media_digest(source)
    target = tenant_dir / f"legacy-{media_id}"
    if target.exists() or target.is_symlink():
        if not target.is_symlink() and target.is_file() and _media_digest(target) == expected:
            return target
        # A different existing file is not ours; never overwrite it.
        target = tenant_dir / f"legacy-{media_id}-{uuid4().hex}"
    created = False
    try:
        with target.open("xb") as output:
            created = True
            with source.open("rb") as input_file:
                shutil.copyfileobj(input_file, output)
            output.flush()
            os.fsync(output.fileno())
        if _media_digest(target) != expected or _media_digest(source) != expected:
            raise OSError("Legacy media copy did not verify")
    except OSError:
        if created:
            target.unlink(missing_ok=True)
        raise
    return target

def _constraint_exists(connection: Connection, schema: str, table: str, name: str) -> bool:
    return bool(connection.scalar(text(
        """
        SELECT 1 FROM pg_constraint con
        JOIN pg_class rel ON rel.oid = con.conrelid
        JOIN pg_namespace nsp ON nsp.oid = rel.relnamespace
        WHERE nsp.nspname = :schema AND rel.relname = :table AND con.conname = :name
        """
    ), {"schema": schema, "table": table, "name": name}))


def _index_exists(connection: Connection, schema: str, name: str) -> bool:
    return bool(connection.scalar(text(
        "SELECT 1 FROM pg_class idx JOIN pg_namespace nsp ON nsp.oid = idx.relnamespace "
        "WHERE nsp.nspname = :schema AND idx.relname = :name"
    ), {"schema": schema, "name": name}))


def _drop_unique(connection: Connection, table: str, name: str) -> None:
    connection.execute(text(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}"))
    connection.execute(text(f"DROP INDEX IF EXISTS {name}"))


def classify_catalogue(engine: Engine) -> dict[str, list[str]]:
    inspector = inspect(engine)
    unclassified = []
    missing = []
    present = set(inspector.get_table_names())
    if engine.dialect.name == "postgresql":
        present.update(f"flocki_lyrics.{name}" for name in inspector.get_table_names(schema="flocki_lyrics"))
    expected = set(SHARED_TABLES) | set(TENANT_TABLES)
    for name in sorted(present):
        plain = name.split(".")[-1]
        if plain in SHARED_VIEWS:
            continue
        if plain not in expected and name not in expected:
            unclassified.append(name)
    for name in sorted(expected):
        if name not in present and name.split(".")[-1] not in present:
            missing.append(name)
    return {"unclassified": unclassified, "missing": missing}


def repair_composite_tenant_foreign_keys(connection: Connection) -> None:
    """Repair legacy non-composite tenant FKs, including truncated-name collisions.

    Deliberately let ADD CONSTRAINT validate all existing rows. A cross-tenant
    reference must be investigated rather than silently repaired or deleted.
    """
    if connection.dialect.name != "postgresql":
        return
    _composite_foreign_keys(connection, _tenant_tables(connection))


def apply_trello_isolation(connection: Connection) -> None:
    """Install RLS for Trello tenant tables without re-running full tenant isolation."""
    if connection.dialect.name != "postgresql":
        return
    tables = [item for item in _tenant_tables(connection) if item[1] in {
        "trello_oauth_states", "trello_connections",
        "trello_board_mappings", "trello_column_mappings",
        "trello_sync_outbox", "trello_sync_inbox",
        "trello_task_mappings", "trello_sync_conflicts",
        "trello_member_mappings", "trello_comment_mappings",
        "trello_sync_runs", "trello_sync_audit",
    }]
    if tables:
        for schema, table in tables:
            _add_tenant_column(connection, schema, table, CITYCHURCH_ID)
        _postgres_constraints(connection, tables)
        _install_telegram_tenant_rls(connection, tables)
    _repair_tenant_role_grants(connection)
    _repair_tenant_policies(connection)
    for table in ("trello_board_registry", "trello_webhook_registrations"):
        if not inspect(connection).has_table(table):
            continue
        connection.execute(text(
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO {RUNTIME_ROLE}, {CONTROL_ROLE}"
        ))
        fk_name = f"fk_{table}_tenant"
        if not _constraint_exists(connection, "public", table, fk_name):
            connection.execute(text(
                f"ALTER TABLE {table} ADD CONSTRAINT {fk_name} "
                "FOREIGN KEY (tenant_id) REFERENCES tenants(id)"
            ))
        connection.execute(text(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY"))
        connection.execute(text(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY"))
        connection.execute(text(f"DROP POLICY IF EXISTS {table}_runtime_select ON {table}"))
        connection.execute(text(
            f"CREATE POLICY {table}_runtime_select ON {table} "
            f"FOR SELECT TO {RUNTIME_ROLE} USING (true)"
        ))
        connection.execute(text(f"DROP POLICY IF EXISTS {table}_runtime_write ON {table}"))
        connection.execute(text(
            f"""
            CREATE POLICY {table}_runtime_write ON {table}
            FOR ALL TO {RUNTIME_ROLE}
            USING (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            WITH CHECK (tenant_id = NULLIF(current_setting('{TENANT_SETTING}', true), '')::uuid)
            """
        ))
        connection.execute(text(f"DROP POLICY IF EXISTS {table}_control ON {table}"))
        connection.execute(text(
            f"CREATE POLICY {table}_control ON {table} "
            f"FOR ALL TO {CONTROL_ROLE} USING (true) WITH CHECK (true)"
        ))
        connection.execute(text(f"DROP POLICY IF EXISTS {table}_owner ON {table}"))
        connection.execute(text(
            f"""
            CREATE POLICY {table}_owner ON {table}
            FOR ALL TO CURRENT_USER
            USING (true) WITH CHECK (true)
            """
        ))
        connection.execute(text(f"REVOKE ALL ON {table} FROM PUBLIC"))


def apply_custom_field_tab_isolation(connection: Connection) -> None:
    """Install tenant isolation on the new tabs without disturbing existing sessions."""
    tables = _tenant_tables(connection)
    new_tables = [item for item in tables if item[1] == "custom_field_tabs"]
    for schema, table in new_tables:
        _add_tenant_column(connection, schema, table, CITYCHURCH_ID)
    _postgres_constraints(connection, new_tables)
    _install_telegram_tenant_rls(connection, new_tables)
    # The old value table is polymorphic. A generated person key gives new and
    # changed Person answers a database-level same-tenant parent constraint,
    # without deleting legacy orphan rows during rollout.
    connection.execute(text("""
        ALTER TABLE custom_field_values ADD COLUMN IF NOT EXISTS person_id INTEGER
        GENERATED ALWAYS AS (CASE WHEN entity_type = 'person' THEN entity_id ELSE NULL END) STORED
    """))
    if not _constraint_exists(connection, "public", "custom_field_values", "fk_custom_field_value_person_tenant"):
        connection.execute(text("""
            ALTER TABLE custom_field_values ADD CONSTRAINT fk_custom_field_value_person_tenant
            FOREIGN KEY (tenant_id, person_id) REFERENCES people(tenant_id, id) ON DELETE CASCADE NOT VALID
        """))
    connection.execute(text("CREATE INDEX IF NOT EXISTS ix_custom_field_values_tenant_person ON custom_field_values(tenant_id, person_id)"))
    # Include the existing definitions when converting their new foreign key.
    _composite_foreign_keys(connection, tables)
    _repair_tenant_role_grants(connection)
    _repair_tenant_policies(connection)


def apply_reporting_isolation(connection: Connection) -> None:
    """New report definitions require the same forced RLS and composite FKs."""
    tables = [item for item in _tenant_tables(connection) if item[1] in {"report_definitions", "report_attendance_meetings", "report_attendance_marks"}]
    for schema, table in tables:
        _add_tenant_column(connection, schema, table, CITYCHURCH_ID)
    _postgres_constraints(connection, tables)
    _install_telegram_tenant_rls(connection, tables)
    _composite_foreign_keys(connection, _tenant_tables(connection))
