from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from src.app.model_registry import import_all_models
from src.app.schema_updates import REVISIONS, apply_schema_updates


def _engine():
    return create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )


def _people_columns(engine):
    with engine.connect() as connection:
        return [row[1] for row in connection.execute(text("PRAGMA table_info(people)"))]


def _versions(engine):
    with engine.connect() as connection:
        return connection.execute(text("SELECT version FROM schema_migrations ORDER BY version")).scalars().all()


def test_column_sync_preserves_existing_rows_and_transaction_rolls_back():
    import_all_models()
    engine = _engine()
    with engine.begin() as connection:
        connection.execute(text(
            "CREATE TABLE people (id INTEGER PRIMARY KEY, first_name VARCHAR, last_name VARCHAR)"
        ))
        connection.execute(text(
            "INSERT INTO people (id, first_name, last_name) VALUES (1, 'Ada', 'Lovelace')"
        ))

    try:
        with engine.begin() as connection:
            connection.execute(text("UPDATE people SET first_name = 'Changed' WHERE id = 1"))
            raise RuntimeError("force rollback")
    except RuntimeError:
        pass

    with engine.connect() as connection:
        assert connection.execute(text("SELECT first_name FROM people WHERE id = 1")).scalar() == "Ada"

    apply_schema_updates(engine)
    columns = _people_columns(engine)
    assert "preferred_name" in columns
    assert "lifecycle_status" in columns
    with engine.connect() as connection:
        assert connection.execute(text("SELECT first_name, last_name FROM people WHERE id = 1")).one() == ("Ada", "Lovelace")
    assert _versions(engine) == list(REVISIONS)

    apply_schema_updates(engine)
    assert _versions(engine) == list(REVISIONS)


def test_events_revision_applies_on_top_of_revision_001():
    import_all_models()
    engine = _engine()
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE schema_migrations (version VARCHAR PRIMARY KEY, applied_at TIMESTAMP)"))
        connection.execute(text("INSERT INTO schema_migrations (version) VALUES ('001_people_groups_expansion')"))

    apply_schema_updates(engine)
    tables = set(inspect(engine).get_table_names())
    assert {"event_types", "event_series", "event_occurrences", "service_plan_items", "dashboard_layouts"} <= tables
    assert _versions(engine) == list(REVISIONS)


def test_ministry_upgrade_preserves_ids_and_sets_stable_distinct_types():
    from src.app.departments.ministry_types import CORPORATE_READING, WORSHIP, custom_key

    engine = _engine()
    apply_schema_updates(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '019_ministry_types_and_features'"))
        connection.execute(text(
            "INSERT INTO departments (id, name, show_in_main_menu, active, created_at, updated_at, address_map_enabled, roster_enabled) "
            "VALUES (10, 'Bible Readers', 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0), "
            "(11, 'Worship Ministry', 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0), "
            "(12, 'Community Care', 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0), "
            "(13, 'Bible Readers', 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0)"
        ))
    apply_schema_updates(engine)
    with engine.begin() as connection:
        rows = connection.execute(text(
            "SELECT id, ministry_key, address_map_enabled, roster_enabled FROM departments ORDER BY id"
        )).all()
        assert rows[:3] == [(10, CORPORATE_READING, 0, 1), (11, WORSHIP, 1, 0), (12, custom_key("Community Care"), 0, 0)]
        assert rows[3][0] == 13 and rows[3][1].startswith("custom:")
        connection.execute(text("UPDATE departments SET name = 'Sunday Readers', roster_enabled = 0 WHERE id = 10"))
    apply_schema_updates(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT name, ministry_key, roster_enabled FROM departments WHERE id = 10")).one() == (
            "Sunday Readers", CORPORATE_READING, 0,
        )
