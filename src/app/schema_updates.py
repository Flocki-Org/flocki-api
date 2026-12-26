"""Versioned, idempotent schema updates for databases that already have data.

`Base.metadata.create_all` creates missing tables and is not enough on its own:
it does not add columns to tables that already exist. Each revision adds those
columns and indexes without dropping anything. Revision 002 adds the events,
order-of-service and dashboard tables; the group meeting columns it replaces
are left in place, unused.

PostgreSQL DDL runs inside a transaction, so a failure rolls the revision back.
"""

from __future__ import annotations

import logging
from pathlib import Path

from sqlalchemy import inspect, select, text
from sqlalchemy.engine import Connection, Engine

from src.app.database import Base, engine as default_engine
from src.app.model_registry import import_all_models

logger = logging.getLogger(__name__)

REVISIONS = (
    "001_people_groups_expansion",
    "002_events_services_dashboard",
    "003_named_service_templates",
    "004_browser_sessions",
    "005_service_leaders",
    "006_song_classification",
    "007_service_theme",
    "008_sermon_library",
    "009_service_plan_item_groups",
    "010_service_worship_team_default",
    "011_song_lyric_index",
    "012_service_item_preparation",
    "013_access_accounts",
    "014_user_profile_avatars",
    "015_standalone_account_roles",
    "016_notifications",
    "017_song_label_reasons",
    "018_ministry_duty_assignments",
    "019_ministry_types_and_features",
    "020_service_plan_sections",
    "021_ministry_names_and_icons",
    "022_personal_navigation_order",
    "023_church_website",
    "024_public_events",
    "025_reusable_venues",
    "026_rotating_event_venues",
    "027_rotation_changes",
    "028_people_directory_views",
    "029_people_flows",
    "030_group_access_roles",
    "031_flow_tasks",
    "032_slack_outbox",
    "033_domain_notifications",
    "034_notification_activity_filters",
    "035_notification_access_requests",
    "036_notification_email",
    "037_roster_replies",
    "038_ministry_access",
    "039_notification_recipients",    
    "040_flow_rules",
    "041_group_responsibilities",
    "042_event_type_ministries",
    "043_ministry_events",
    "044_ministry_tasks",
    "045_ministry_task_column_rules",
    "046_notification_rule_target_kind",
    "047_ministry_task_completion",
    "048_team_lineups",
    "049_roster_records",
    "050_rosterable_groups",
    "051_automatic_ministry_groups",
    "052_roster_omissions",
    "053_roster_coverage_requests",
    "054_skip_leader_default",
    "055_call_to_worship_reading",
    "056_tenant_isolation",
    "057_tenant_business_uniques",
    "058_tenant_model_uniques",
    "059_shared_registry_rls",
    "060_demo_tenant_mode",
    "061_repair_composite_tenant_fks",
    "062_roster_assignment_note",
    "063_outbox_leases",
    "064_telegram_config",
    "065_telegram_linking",
    "066_telegram_delivery",
    "067_telegram_roster_callbacks",
    "068_telegram_review_fixes",
    "069_people_custom_field_tabs",
    "070_trello_auth",
    "071_trello_mappings",
    "072_trello_sync",
    "073_trello_phase4",
    "074_trello_phase5",
    "075_trello_phase6",
    "076_trello_phase7",
    "077_trello_worker_claims",
    "078_reporting_foundation",
    "079_reporting_attendance",
    "080_reporting_first_visits",
)
REVISION = REVISIONS[-1]
SQL_DIR = Path(__file__).resolve().parents[2] / "sql" / "migrations"


def apply_schema_updates(bound_engine: Engine | None = None) -> None:
    import_all_models()
    db_engine = bound_engine or default_engine
    with db_engine.begin() as connection:
        if connection.dialect.name == "postgresql":
            connection.execute(text("SELECT pg_advisory_xact_lock(4671942501)"))
        # Move the old physical tables before metadata creation can make empty copies.
        renamed = _rename_legacy_ministry_tables(connection)
        Base.metadata.create_all(bind=connection)
        _ensure_migrations_table(connection)
        applied = _applied_versions(connection)
        pending = [revision for revision in REVISIONS if revision not in applied]
        if connection.dialect.name == "postgresql":
            for revision in pending:
                _apply_sql_file(connection, SQL_DIR / f"{revision}.sql")
        if "049_roster_records" in pending:
            from src.app.rosters.records import upgrade
            upgrade(connection)
        if "047_ministry_task_completion" in pending:
            # Upgrade old boards once. Never infer completion from a later rename.
            if not any(c["name"] == "marks_completed" for c in inspect(connection).get_columns("ministry_task_columns")):
                connection.execute(text(
                    "ALTER TABLE ministry_task_columns ADD COLUMN marks_completed BOOLEAN NOT NULL DEFAULT FALSE"
                ))
                connection.execute(text(
                    "UPDATE ministry_task_columns SET marks_completed = TRUE WHERE lower(trim(name)) = 'done'"
                ))
        if "050_rosterable_groups" in pending and not any(c["name"] == "rosterable" for c in inspect(connection).get_columns("groups")):
            connection.execute(text("ALTER TABLE groups ADD COLUMN rosterable BOOLEAN NOT NULL DEFAULT TRUE"))
        if "051_automatic_ministry_groups" in pending and not any(
            c["name"] == "automatic" for c in inspect(connection).get_columns("groups")
        ):
            connection.execute(text("ALTER TABLE groups ADD COLUMN automatic BOOLEAN NOT NULL DEFAULT FALSE"))
        _sync_missing_columns(connection)
        if "068_telegram_review_fixes" in pending:
            # The migration owner is also subject to FORCE RLS on upgraded databases.
            # Bind each tenant explicitly before cleaning its legacy data.
            from src.app.tenancy.classification import TENANT_SETTING
            if connection.dialect.name == "postgresql":
                tenant_ids = connection.execute(text("SELECT id FROM tenants")).scalars().all()
                for tenant_id in tenant_ids:
                    connection.execute(text("SELECT set_config(:key, :value, true)"),
                                       {"key": TENANT_SETTING, "value": str(tenant_id)})
                    connection.execute(text("""UPDATE telegram_person_links SET state='pending', notify=false,
                        approval_method=NULL, approved_at=NULL, approved_by=NULL
                        WHERE approval_method='channel' AND state='active'"""))
                    connection.execute(text("""UPDATE telegram_group_maps SET state='revoked' WHERE state='active'
                        AND (tenant_id, group_id) IN (SELECT tenant_id, group_id FROM telegram_group_maps
                        WHERE state='active' GROUP BY tenant_id, group_id HAVING count(*) > 1)"""))
                    connection.execute(text("""UPDATE telegram_updates SET payload='{}',
                        status=CASE WHEN status='pending' THEN 'ignored' ELSE status END,
                        processed_at=COALESCE(processed_at, now()) WHERE config_version=0"""))
                connection.execute(text("SELECT set_config(:key, '', true)"), {"key": TENANT_SETTING})
        _sync_missing_indexes(connection)
        if "039_notification_recipients" in pending:
            _remove_role_recipients(connection)
        if "040_flow_rules" in pending:
            from src.app.domain_events.flow_rules import migrate
            migrate(connection)
        if "034_notification_activity_filters" in pending:
            # Never turn an old worship-scoped rule into a church-wide send.
            # Keep the old filter visible for an administrator to review.
            from src.app.domain_events.models import Rule
            connection.execute(Rule.__table__.update().where(
                Rule.event_type == "service_plan.finalized",
                Rule.scope_id.is_not(None),
            ).values(enabled=False))
        if "019_ministry_types_and_features" in pending:
            from src.app.departments.ministry_types import backfill_ministry_types
            backfill_ministry_types(connection)
        if "041_group_responsibilities" in pending:
            _group_responsibilities(connection)
        if "042_event_type_ministries" in pending:
            from src.app.events.ministry_links import identify_preloaded_types, link_defaults_for_types
            identify_preloaded_types(connection)
            link_defaults_for_types(connection)
        if "043_ministry_events" in pending:
            connection.execute(text("UPDATE ministries SET events_enabled = :shown WHERE events_enabled IS NULL"),
                               {"shown": True})
        if "044_ministry_tasks" in pending:
            connection.execute(text("UPDATE ministries SET tasks_enabled = :shown WHERE tasks_enabled IS NULL"),
                               {"shown": False})
        if "051_automatic_ministry_groups" in pending:
            from src.app.groups.automatic import reconcile
            reconcile(connection)
        if "055_call_to_worship_reading" in pending:
            from src.app.events.call_to_worship import migrate_call_to_worship_readings
            migrate_call_to_worship_readings(connection)
        if "056_tenant_isolation" in pending:
            from src.app.tenancy.migrate import apply_tenant_isolation
            apply_tenant_isolation(connection)
        if "057_tenant_business_uniques" in pending or "058_tenant_model_uniques" in pending:
            from src.app.tenancy.migrate import replace_business_uniques
            replace_business_uniques(connection)
        if "059_shared_registry_rls" in pending:
            from src.app.tenancy.migrate import apply_shared_registry_rls
            apply_shared_registry_rls(connection)
        if "061_repair_composite_tenant_fks" in pending:
            from src.app.tenancy.migrate import repair_composite_tenant_foreign_keys
            repair_composite_tenant_foreign_keys(connection)
        if connection.dialect.name == "postgresql" and any(r.startswith(("064_", "065_", "066_", "067_", "068_")) for r in pending):
            from src.app.tenancy.migrate import apply_telegram_isolation
            apply_telegram_isolation(connection)
        if "069_people_custom_field_tabs" in pending and connection.dialect.name == "postgresql":
            from src.app.tenancy.migrate import apply_custom_field_tab_isolation
            apply_custom_field_tab_isolation(connection)
        if any(revision in pending for revision in ("070_trello_auth", "071_trello_mappings", "072_trello_sync", "073_trello_phase4", "074_trello_phase5", "075_trello_phase6", "076_trello_phase7")) and connection.dialect.name == "postgresql":
            from src.app.tenancy.migrate import apply_trello_isolation
            apply_trello_isolation(connection)
        if any(r in pending for r in ("078_reporting_foundation", "079_reporting_attendance")) and connection.dialect.name == "postgresql":
            from src.app.tenancy.migrate import apply_reporting_isolation
            apply_reporting_isolation(connection)
        if renamed and connection.dialect.name == "postgresql":
            _legacy_ministry_views(connection, renamed)
        for revision in pending:
            connection.execute(
                text("INSERT INTO schema_migrations (version) VALUES (:version)"),
                {"version": revision},
            )
            logger.info("Applied schema revision %s", revision)


_MINISTRY_TABLE_NAMES = (
    ("departments", "ministries"),
    ("department_people", "ministry_people"),
    ("department_groups", "ministry_groups"),
)


def _rename_legacy_ministry_tables(connection: Connection) -> list[tuple[str, str]]:
    tables = set(inspect(connection).get_table_names())
    renamed = [(old, new) for old, new in _MINISTRY_TABLE_NAMES if old in tables]
    for old, new in renamed:
        if new in tables:
            raise RuntimeError(f"Both {old} and {new} exist as tables. Reconcile them before migration.")
    quote = connection.dialect.identifier_preparer.quote_identifier
    # Names come only from the fixed migration table map, not from query input.
    for old, new in renamed:
        connection.execute(text(f"ALTER TABLE {quote(old)} RENAME TO {quote(new)}"))  # nosemgrep: avoid-sqlalchemy-text
    return renamed


def _legacy_ministry_views(connection: Connection, renamed: list[tuple[str, str]]) -> None:
    # Preserve old API access during rollout without granting the views to
    # Supabase API roles. Quote fixed migration identifiers, bind catalog values.
    quote = connection.dialect.identifier_preparer.quote_identifier
    allowed_pairs = set(_MINISTRY_TABLE_NAMES)
    if any(pair not in allowed_pairs for pair in renamed):
        raise ValueError("Unrecognized ministry migration table pair.")
    for old, new in renamed:
        old_name, new_name = quote(old), quote(new)
        invoker = " WITH (security_invoker = true)" if connection.dialect.server_version_info >= (15,) else ""
        connection.execute(text(f"CREATE VIEW {old_name}{invoker} AS SELECT * FROM {new_name}"))  # nosemgrep: avoid-sqlalchemy-text
        connection.execute(text(f"REVOKE ALL ON {old_name} FROM PUBLIC"))  # nosemgrep: avoid-sqlalchemy-text
        for role in ("anon", "authenticated"):
            if connection.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :role"), {"role": role}):
                connection.execute(text(f"REVOKE ALL ON {old_name} FROM {quote(role)}"))  # nosemgrep: avoid-sqlalchemy-text


def _ensure_migrations_table(connection: Connection) -> None:
    connection.execute(
        text(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version VARCHAR(255) PRIMARY KEY,
                applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
    )


def _applied_versions(connection: Connection) -> set[str]:
    rows = connection.execute(text("SELECT version FROM schema_migrations"))
    return {row[0] for row in rows}


def _apply_sql_file(connection: Connection, path: Path) -> None:
    if not path.exists():
        logger.info("No SQL file at %s; column sync still runs", path)
        return
    script = path.read_text()
    for statement in _statements(script):
        connection.execute(text(statement))


def _statements(script: str) -> list[str]:
    statements = []
    for chunk in script.split(";"):
        lines = []
        for line in chunk.splitlines():
            stripped = line.strip()
            if stripped.startswith("--"):
                continue
            lines.append(line)
        statement = "\n".join(lines).strip()
        if statement:
            statements.append(statement)
    return statements


def _sync_missing_columns(connection: Connection) -> None:
    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    quote = connection.dialect.identifier_preparer.quote_identifier
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_columns = {column["name"] for column in inspector.get_columns(table.name)}
        for column in table.columns:
            if column.name in existing_columns:
                continue
            column_type = column.type.compile(dialect=connection.dialect)
            # Always nullable. A NOT NULL column without a server default cannot
            # be added to a populated table.
            connection.execute(
                # ORM metadata supplies the names and compiled SQL type.
                text(f"ALTER TABLE {quote(table.name)} ADD COLUMN {quote(column.name)} {column_type} NULL")  # nosemgrep: avoid-sqlalchemy-text
            )
            existing_columns.add(column.name)
            logger.info("Added column %s.%s", table.name, column.name)


def _sync_missing_indexes(connection: Connection) -> None:
    inspector = inspect(connection)
    existing_tables = set(inspector.get_table_names())
    for table in Base.metadata.sorted_tables:
        if table.name not in existing_tables:
            continue
        existing_indexes = {index["name"] for index in inspector.get_indexes(table.name)}
        for index in table.indexes:
            if not index.name or index.name in existing_indexes:
                continue
            index.create(bind=connection)
            logger.info("Added index %s on %s", index.name, table.name)


def _remove_role_recipients(connection):
    from src.app.domain_events.models import Rule
    from src.app.people_flows.models import Step
    from src.app.slack import State

    rules = Rule.__table__
    connection.execute(rules.delete().where(rules.c.target_kind.in_(("role", "email_role", "slack_dm_role"))))
    steps = Step.__table__
    for pk, actions in connection.execute(select(steps.c.id, steps.c.actions)):
        cleaned = []
        for action in actions:
            targets = [key for key in action["targets"] if not key.startswith("role:")]
            if targets:
                cleaned.append({**action, "targets": targets})
        if cleaned != actions:
            connection.execute(steps.update().where(steps.c.id == pk).values(actions=cleaned))

    state = State.__table__
    config = connection.scalar(select(state.c.data).where(state.c.key == "config"))
    if config:
        # Removing a trusted mapping can widen an unscoped channel's audience.
        # Pause affected broadcasts until the remaining mappings are reviewed.
        mappings = config.get("channel_mappings", config.get("routes", []))
        channels = {row["channel"] for row in mappings if row.get("channel")
                    and not row.get("private") and row["owner"].startswith("role:")}
        if channels:
            connection.execute(rules.update().where(
                rules.c.target_kind == "channel", rules.c.scope_id.is_(None),
                rules.c.target_id.in_(channels),
            ).values(enabled=False))
        for key in ("routes", "channel_mappings"):
            if key in config:
                config[key] = [row for row in config[key] if not row["owner"].startswith("role:")]
        connection.execute(state.update().where(state.c.key == "config").values(data=config))


def _group_responsibilities(connection):
    """Only explicit organisation records are transferred. Never infer membership from access."""
    from src.app.departments.ministry_types import GROUP_IDENTITIES
    from src.app.departments.models.database.models import Department, DepartmentPerson
    from src.app.groups.models.database.models import Group, GroupMembership
    from src.app.departments.organisation import member_ids
    from src.app.people_flows.models import Step, Run
    from src.app.domain_events.models import Rule

    from src.app.access.models import MinistryBinding, Role

    # The appointment itself now supplies coordinator access. Remove duplicate mappings.
    connection.execute(MinistryBinding.__table__.delete().where(
        MinistryBinding.role_id.in_(select(Role.id).where(Role.key == "ministry-coordinator"))
    ))
    connection.execute(Rule.__table__.update().where(Rule.scope_role_id.is_not(None)).values(enabled=False))
    connection.execute(Step.__table__.update().where(Step.owner.like("role:%")).values(owner=None))
    connection.execute(Run.__table__.update().where(Run.assignee.like("role:%")).values(
        assignee=None, version=Run.version+1))
    for mid, name in connection.execute(select(Department.id,Department.name).where(
            Department.ministry_key.in_(GROUP_IDENTITIES))):
        rows = connection.execute(select(DepartmentPerson.id,DepartmentPerson.person_id,DepartmentPerson.notes)
                                  .where(DepartmentPerson.department_id==mid)).all()
        if not rows:
            continue
        active = set(connection.scalars(member_ids(mid)))
        gid = None
        for row_id, pid, notes in rows:
            if pid not in active or notes:
                if gid is None:
                    gid = connection.execute(Group.__table__.insert().values(
                        name=f"{name} members",department_id=mid)).inserted_primary_key[0]
                connection.execute(GroupMembership.__table__.insert().values(
                    group_id=gid,person_id=pid,notes=notes))
            connection.execute(DepartmentPerson.__table__.delete().where(DepartmentPerson.id==row_id))
