from sqlalchemy import create_engine, inspect, text
from sqlalchemy.pool import StaticPool

from src.app.model_registry import import_all_models
from src.app.schema_updates import REVISIONS, SQL_DIR, _statements, apply_schema_updates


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


def test_migration_comments_are_removed_before_statement_splitting():
    script = """-- A migration comment; neither fragment is SQL.
        SELECT 1;
        -- Another comment; still not SQL.
        SELECT 2;
    """
    assert _statements(script) == ["SELECT 1", "SELECT 2"]


def test_reporting_migration_sql_statements():
    # Revision 079 is metadata-only. Its comment must not produce a statement.
    assert _statements((SQL_DIR / "079_reporting_attendance.sql").read_text()) == []
    assert _statements((SQL_DIR / "078_reporting_foundation.sql").read_text()) == [
        "ALTER TABLE ministry_tasks ADD COLUMN IF NOT EXISTS column_entered_at TIMESTAMP",
    ]
    assert _statements((SQL_DIR / "080_reporting_first_visits.sql").read_text()) == [
        "ALTER TABLE report_attendance_meetings ADD COLUMN IF NOT EXISTS projection_revision INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE report_attendance_marks ADD COLUMN IF NOT EXISTS first_visit BOOLEAN NOT NULL DEFAULT FALSE",
    ]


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
    assert {"event_types", "event_series", "event_occurrences", "service_plan_items", "dashboard_layouts", "navigation_preferences"} <= tables
    assert _versions(engine) == list(REVISIONS)


def test_ministry_upgrade_preserves_ids_and_sets_stable_distinct_types():
    from src.app.departments.ministry_types import custom_key

    engine = _engine()
    apply_schema_updates(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '019_ministry_types_and_features'"))
        connection.execute(text(
            "INSERT INTO ministries (id, name, show_in_main_menu, active, created_at, updated_at, address_map_enabled, roster_enabled) "
            "VALUES (10, 'Bible Readers', 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0), "
            "(11, 'Worship Ministry', 1, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0), "
            "(12, 'Community Care', 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0), "
            "(13, 'Bible Readers', 0, 1, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, 0, 0)"
        ))
    apply_schema_updates(engine)
    with engine.begin() as connection:
        rows = connection.execute(text(
            "SELECT id, ministry_key, address_map_enabled, roster_enabled FROM ministries ORDER BY id"
        )).all()
        assert rows[:3] == [(10, custom_key("Bible Readers"), 0, 0), (11, custom_key("Worship Ministry"), 1, 0), (12, custom_key("Community Care"), 0, 0)]
        assert rows[3][0] == 13 and rows[3][1].startswith("custom:") and rows[3][1] != rows[0][1]
        connection.execute(text("UPDATE ministries SET name = 'Sunday Readers', roster_enabled = 0 WHERE id = 10"))
    apply_schema_updates(engine)
    with engine.connect() as connection:
        assert connection.execute(text("SELECT name, ministry_key, roster_enabled FROM ministries WHERE id = 10")).one() == (
            "Sunday Readers", custom_key("Bible Readers"), 0,
        )


def test_ministry_table_rename_retains_associations_and_foreign_keys():
    engine = _engine()
    apply_schema_updates(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '021_ministry_names_and_icons'"))
        for new, old in [("ministry_groups", "department_groups"), ("ministry_people", "department_people"), ("ministries", "departments")]:
            connection.execute(text(f"ALTER TABLE {new} RENAME TO {old}"))
        connection.execute(text("INSERT INTO departments (id, name, active, ministry_key, address_map_enabled, roster_enabled, created_at, updated_at) "
                                "VALUES (21, 'Bible Study', TRUE, 'bible-study', TRUE, FALSE, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"))
        assert connection.scalar(text("SELECT tasks_enabled FROM departments WHERE id = 21")) == 0
        connection.execute(text("INSERT INTO department_groups (department_id, group_id, created_at) VALUES (21, 17, CURRENT_TIMESTAMP)"))
        connection.execute(text("INSERT INTO department_people (department_id, person_id, created_at) VALUES (21, 43, CURRENT_TIMESTAMP)"))
        connection.execute(text("UPDATE departments SET icon = 'book-open' WHERE id = 21"))
    apply_schema_updates(engine)
    apply_schema_updates(engine)
    with engine.connect() as connection:
        checker = inspect(connection)
        assert not {"departments", "department_groups", "department_people"} & set(checker.get_table_names())
        assert connection.execute(text("SELECT name, ministry_key, icon FROM ministries WHERE id = 21")).one() == (
            "Bible Study", "bible-study", "book-open",
        )
        assert connection.scalar(text("SELECT tasks_enabled FROM ministries WHERE id = 21")) == 0
        assert connection.scalar(text("SELECT group_id FROM ministry_groups WHERE department_id = 21")) == 17
        assert connection.scalar(text("SELECT person_id FROM ministry_people WHERE department_id = 21")) == 43
        for table in ("ministry_groups", "ministry_people", "app_roles", "groups", "ministry_duty_assignments"):
            assert any(fk["referred_table"] == "ministries" for fk in checker.get_foreign_keys(table))


def test_group_responsibility_upgrade_runs_after_shared_flow_rules():
    engine = _engine()
    apply_schema_updates(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migrations WHERE version='041_group_responsibilities'"))
        connection.execute(text("INSERT INTO domain_event_types (key,label,scope_kind) VALUES ('test.task','Test','party')"))
        connection.execute(text("INSERT INTO domain_notification_rules (event_type,scope_role_id,target_kind,target_id,enabled,created_at,updated_at) VALUES ('test.task',2,'person','1',1,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)"))
    apply_schema_updates(engine)
    with engine.connect() as connection:
        assert connection.scalar(text("SELECT enabled FROM domain_notification_rules WHERE event_type='test.task'")) == 0


def test_task_completion_backfill_only_runs_once():
    engine = _engine()
    apply_schema_updates(engine)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '047_ministry_task_completion'"))
        connection.execute(text("ALTER TABLE ministry_task_columns DROP COLUMN marks_completed"))
        connection.execute(text(
            "INSERT INTO ministry_task_columns (ministry_id, name, position) VALUES (1, 'Done', 0), (1, 'Review', 1)"
        ))
    apply_schema_updates(engine)
    with engine.begin() as connection:
        assert connection.execute(text(
            "SELECT marks_completed FROM ministry_task_columns ORDER BY position"
        )).scalars().all() == [1, 0]
        connection.execute(text("UPDATE ministry_task_columns SET name = 'Resolved' WHERE position = 0"))
        connection.execute(text("UPDATE ministry_task_columns SET name = 'Done' WHERE position = 1"))
    apply_schema_updates(engine)
    with engine.connect() as connection:
        assert connection.execute(text(
            "SELECT marks_completed FROM ministry_task_columns ORDER BY position"
        )).scalars().all() == [1, 0]


def test_automatic_groups_backfill_mixed_links_once_without_adopting_existing_groups():
    from sqlalchemy import select
    from src.app.departments.models.database.models import Department, DepartmentGroup
    from src.app.groups.models.database.models import Group
    engine = _engine()
    apply_schema_updates(engine)
    with engine.begin() as c:
        c.execute(Department.__table__.insert().values(id=8, name="Welcome"))
        c.execute(Group.__table__.insert().values(id=41, department_id=8, name="All Welcome Members"))
        c.execute(Group.__table__.insert().values(id=42, name="B", rosterable=False))
        c.execute(DepartmentGroup.__table__.insert(), [dict(department_id=8, group_id=i) for i in (41, 42)])
        c.execute(text("DELETE FROM schema_migrations WHERE version = '051_automatic_ministry_groups'"))
        c.execute(text("DROP INDEX ux_automatic_ministry_group"))
        c.execute(text("ALTER TABLE groups DROP COLUMN automatic"))
    for _ in range(2):
        apply_schema_updates(engine)
        with engine.connect() as c:
            assert c.scalar(select(Group.name).where(Group.automatic.is_(True))) == "All Welcome Members (Automatic)"
            assert c.execute(select(Group.id, Group.automatic, Group.rosterable).order_by(Group.id)).all() == [
                (41, False, True), (42, False, False), (43, True, False)]


def test_call_to_worship_readings_migrate_to_the_dedicated_item_type():
    import json
    from datetime import datetime

    engine = _engine()
    apply_schema_updates(engine)
    now = datetime(2026, 12, 23, 12, 0, 0)
    with engine.begin() as connection:
        connection.execute(text(
            "INSERT INTO service_plan_items (id, position, item_type, title, created_at, updated_at) VALUES "
            "(1, 0, 'reading', 'Call to Worship', :now, :now), "
            "(2, 1, 'custom', '  call   to worship ', :now, :now), "
            "(3, 2, 'reading', 'Romans 8', :now, :now), "
            "(4, 3, 'corporate_reading', 'Call to Worship', :now, :now), "
            "(5, 4, 'custom', 'Welcome', :now, :now)"
        ), {"now": now})
        connection.execute(text(
            "INSERT INTO named_service_templates (id, name, name_key, items) VALUES "
            "(1, 'Sunday', 'sunday', :items)"
        ), {"items": json.dumps([
            {"item_type": "reading", "title": "Call to worship"},
            {"item_type": "reading", "title": "Psalm 23"},
            {"item_type": "custom", "title": "Call to Worship"},
        ])})
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '055_call_to_worship_reading'"))

    apply_schema_updates(engine)
    with engine.connect() as connection:
        rows = connection.execute(text(
            "SELECT id, item_type, title FROM service_plan_items ORDER BY id"
        )).all()
        assert rows == [
            (1, "call_to_worship_reading", "Call to Worship"),
            (2, "call_to_worship_reading", "  call   to worship "),
            (3, "reading", "Romans 8"),
            (4, "corporate_reading", "Call to Worship"),
            (5, "custom", "Welcome"),
        ]
        items = json.loads(connection.execute(text(
            "SELECT items FROM named_service_templates WHERE id = 1"
        )).scalar())
        assert [item["item_type"] for item in items] == [
            "call_to_worship_reading", "reading", "call_to_worship_reading",
        ]
    apply_schema_updates(engine)


def test_roster_note_upgrade_preserves_existing_assignments_and_is_reentrant():
    from datetime import date
    from sqlalchemy.orm import Session
    from src.app.departments.models.database.models import Department
    from src.app.people.models.database.models import Person
    from src.app.rosters.models import DutyAssignment

    engine = _engine()
    apply_schema_updates(engine)
    with Session(engine) as db:
        ministry = Department(name="Readers", roster_enabled=True)
        person = Person(first_name="Reader")
        db.add_all([ministry, person])
        db.flush()
        duty = DutyAssignment(department_id=ministry.id, person_id=person.id,
                              label="Read", duty_date=date(2027, 1, 1), state="published")
        db.add(duty)
        db.commit()
        ident = duty.id
    with engine.begin() as connection:
        connection.execute(text("ALTER TABLE ministry_duty_assignments DROP COLUMN note"))
        connection.execute(text("DELETE FROM schema_migrations WHERE version = '062_roster_assignment_note'"))
    apply_schema_updates(engine)
    with Session(engine) as db:
        old = db.get(DutyAssignment, ident)
        assert (old.label, old.state, old.note) == ("Read", "published", None)
        old.note = "Psalm 23"
        db.commit()
    apply_schema_updates(engine)
    with Session(engine) as db:
        assert db.get(DutyAssignment, ident).note == "Psalm 23"
