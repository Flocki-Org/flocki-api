"""Focused regression coverage for API modules without their own dedicated suite."""
from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool
from starlette.responses import Response

from src.app.audit.daos.auditDAO import AuditDAO, ImportDAO
from src.app.audit.models.database.models import AuditLog
from src.app.customfields.validation import CustomFieldValidationError, normalise_custom_value
from src.app.dashboard.services.dashboardService import DashboardLayoutInput, DashboardService, WIDGET_IDS
from src.app.database import Base
from src.app.departments.ministry_types import WORSHIP, custom_key, legacy_ministry_type, shown_in_main_menu
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.images.routers import image
from src.app.imports.models.bundle import ImportBundle
from src.app.imports.services.importService import ImportService
from src.app.media.services.mediaService import MediaService, NoMediaItemException
from src.app.model_registry import import_all_models
from src.app.people.factories.peopleFactory import PeopleFactory
from src.app.people.models.database.models import Person
from src.app.rosters.service import auto_accept, reading_match
from src.app.users.models.database.models import User
from src.tests.users.test_account_lifecycle import TestPortal, portal, sign_in


@pytest.fixture
def db():
    import_all_models()
    engine = create_engine("sqlite://", poolclass=StaticPool)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        yield session
    engine.dispose()


def test_audit_does_not_store_sensitive_fields_and_is_transactional(db):
    dao = AuditDAO(db)
    dao.record("person", 5, "updated", {"password": "private", "notes": {"raw": "private"},
                                        "changed_at": date(2026, 12, 15)})
    db.rollback()
    assert not list(db.scalars(select(AuditLog)))
    dao.record("person", 5, "updated", {"notes": "private", "password": "", "changed_at": date(2026, 12, 15)})
    dao.record("group", 5, "updated", {"name": "Other entity"})
    db.commit()
    [row] = dao.for_entity("person", 5)
    assert row.summary == {"notes": "updated", "password": None, "changed_at": "2026-12-15"}


@pytest.mark.parametrize("value", ["NaN", "Infinity", "-Infinity"])
def test_custom_field_decimal_rejects_non_finite_numbers(value):
    with pytest.raises(CustomFieldValidationError):
        normalise_custom_value("decimal", value)


@pytest.mark.parametrize(("kind", "value", "column", "expected"), [
    ("number", " 0 ", "value_number", 0),
    ("boolean", " false ", "value_bool", False),
    ("decimal", "0.1001", "value_decimal", Decimal("0.1001")),
    ("date", "2024-02-29", "value_date", date(2024, 2, 29)),
    ("multi_select", ["approved"], "value_json", ["approved"]),
])
def test_custom_field_required_nonblank_values_fill_only_the_typed_column(kind, value, column, expected):
    result = normalise_custom_value(kind, value, ["approved"], required=True)
    assert {key: val for key, val in result.items() if val is not None} == {column: expected}


def test_dashboard_layout_isolated_by_account_and_recovers_old_preferences(db):
    users = [User(first_name="Test", last_name="Member", email=f"{i}@example.com", password="unused")
             for i in range(2)]
    db.add_all(users)
    db.commit()
    a, b = [user.id for user in users]
    dashboard = DashboardService(db)
    layout = dashboard.save_layout(a, DashboardLayoutInput(widgets=[
        {"id": "top_songs", "visible": False}, {"id": "unknown_widget"},
        {"id": "top_songs", "visible": True},
    ]))
    assert layout.customised
    assert layout.widgets[0].id == "top_songs"
    assert not layout.widgets[0].visible
    assert set(row.id for row in layout.widgets) == set(WIDGET_IDS)
    assert len(layout.widgets) == len(WIDGET_IDS)
    assert dashboard.layout(b).widgets[0].id != "top_songs"
    assert not dashboard.reset_layout(a).customised


def test_dashboard_membership_counts_use_active_groups_and_current_people(db):
    people = [
        Person(first_name="Current", last_name="Active group"),
        Person(first_name="Current", last_name="Archived group"),
        Person(first_name="Former", last_name="Archived", archived_at=datetime(2026, 12, 15)),
    ]
    active, archived = Group(name="Active"), Group(name="Archived", status="archived")
    db.add_all([active, archived, *people])
    db.flush()
    db.add_all([
        GroupMembership(group_id=active.id, person_id=people[0].id),
        GroupMembership(group_id=archived.id, person_id=people[1].id),
        GroupMembership(group_id=active.id, person_id=people[2].id),
    ])
    db.commit()
    summary = DashboardService(db).summary(date(2026, 12, 15))
    assert (summary.people_total, summary.groups_active) == (2, 1)
    assert (summary.people_without_group, summary.group_memberships_active) == (1, 1)


def test_ministry_type_decision_uses_stable_identity_and_preserves_explicit_unpin():
    assert legacy_ministry_type("  Worship   Team ") == WORSHIP
    assert legacy_ministry_type("New Worship Team") is None
    assert custom_key("Café  team") == custom_key("CAFE\u0301 team")
    assert custom_key("Café team") != custom_key("Café teams")
    worship = SimpleNamespace(name="Renamed", ministry_key=WORSHIP, show_in_main_menu=None)
    assert shown_in_main_menu(worship)
    worship.show_in_main_menu = False
    assert not shown_in_main_menu(worship)


def test_image_get_preserves_missing_status_and_disables_caching():
    class Media:
        def get_media_item_by_id(self, item_id, as_attachment):
            assert not as_attachment
            if item_id == 1:
                return Response(content="test image", media_type="image/png")
            if item_id == 2:
                return None
            if item_id == 3:
                raise NoMediaItemException("Image was removed")
            raise RuntimeError("internal service detail")

    app = FastAPI()
    app.include_router(image.router)
    app.dependency_overrides[MediaService] = Media
    client = TestPortal(app)
    assert client.get("/images/1").headers["cache-control"] == "private, no-store"
    assert client.get("/images/2").status_code == 404
    assert client.get("/images/3").status_code == 404
    failure = client.get("/images/4")
    assert failure.status_code == 500
    assert "internal service detail" not in failure.text


def test_import_is_idempotent_by_source_and_isolates_bad_rows(db):
    imports = ImportService(db, ImportDAO(db), PeopleFactory(), None, None)
    def load(source, people):
        return imports.import_bundle(ImportBundle(source=source, people=people))["people"]

    assert load("source-a", [{"external_id": "1", "first_name": "First"}])["created"] == 1
    result = load("source-a", [{"external_id": "broken"}, {"external_id": "1", "first_name": "Renamed"}])
    assert result["created"] == 0 and result["updated"] == 1
    assert [error["external_id"] for error in result["errors"]] == ["broken"]
    assert load("source-b", [{"external_id": "1", "first_name": "Different source"}])["created"] == 1
    assert sorted(db.scalars(select(Person.first_name))) == ["Different source", "Renamed"]
    [record] = imports.errors("source-a")
    assert record["external_id"] == "broken"
    assert "payload" not in record
    assert not imports.errors("source-b")


def test_reading_matching_never_guesses_or_overwrites_explicit_assignments():
    normal = SimpleNamespace(item_type="reading", person_id=None, person_name=None, assigned_group_id=None)
    corporate = SimpleNamespace(item_type="corporate_reading", person_id=None, person_name=None, assigned_group_id=None)
    duty = SimpleNamespace(plan_item_kind="reading", person_id=3)
    auto_accept(duty)
    assert reading_match([normal, corporate], [duty]) == (corporate, duty)
    assert duty.response_source == "automatic"
    assert reading_match([normal], [duty]) is None
    assert reading_match([corporate, corporate], [duty]) is None
    assert reading_match([corporate], [duty, duty]) is None
    corporate.person_name = "Guest Reader"
    assert reading_match([corporate], [duty]) is None
    corporate.person_name = None
    duty.response = "declined"
    assert reading_match([corporate], [duty]) is None


def test_group_membership_reactivation_preserves_history_instead_of_creating_duplicate(db):
    from src.app.groups.daos.groupDAO import GroupDAO
    from src.app.groups.models.database.models import GroupRole
    from src.app.groups.services.groupService import AddGroupMember, DuplicateMembershipException, GroupService
    from src.app.people.daos.peopleDAO import PeopleDAO

    group = Group(name="Study")
    person = Person(first_name="Members", last_name="Example")
    db.add_all([group, person, GroupRole(name="Member")])
    db.commit()
    service = GroupService(GroupDAO(db), PeopleDAO(db), PeopleFactory())
    request = AddGroupMember(person_id=person.id, date_joined=date(2025, 2, 1), notes="Existing note")
    created = service.add_member(group.id, request)
    with pytest.raises(DuplicateMembershipException):
        service.add_member(group.id, request)
    left = service.remove_member(group.id, person.id)
    assert left.status == "inactive" and left.date_left
    reactivated = service.add_member(group.id, AddGroupMember(person_id=person.id))
    assert reactivated.status == "active"
    assert reactivated.date_left is None
    assert reactivated.date_joined == created.date_joined
    assert reactivated.notes == "Existing note"
    assert len(list(db.scalars(select(GroupMembership)))) == 1


def test_ministry_type_conflict_rolls_back_without_losing_the_original_ministry(db):
    from src.app.departments.daos.departmentDAO import DepartmentDAO
    from src.app.departments.daos.roleDAO import RoleDAO
    from src.app.departments.services.departmentService import (
        DepartmentCycleException, DepartmentInput, DepartmentInUseException, DepartmentService, DepartmentUpdate,
    )
    from src.app.groups.daos.groupDAO import GroupDAO
    from src.app.people.daos.peopleDAO import PeopleDAO

    service = DepartmentService(DepartmentDAO(db), PeopleDAO(db), GroupDAO(db), RoleDAO(db))
    original = service.create(DepartmentInput(name="Music", ministry_type="worship"))
    child = service.create(DepartmentInput(name="Sunday", parent_id=original.id))
    with pytest.raises(DepartmentInUseException):
        service.create(DepartmentInput(name="Different display name", ministry_type="worship"))
    assert service.get(original.id).name == "Music"
    with pytest.raises(DepartmentCycleException):
        service.update(original.id, DepartmentUpdate(parent_id=child.id))
    assert service.get(original.id).parent_id is None


def test_notification_recipients_are_deduplicated_and_include_neither_actor_nor_disabled_accounts(db):
    from src.app.notifications.models import Notice, Subscription
    from src.app.notifications.service import emit

    users = [User(email=f"notice-{i}@example.com", password="unused", enabled=i != 2) for i in range(4)]
    db.add_all(users)
    db.flush()
    actor, subscriber, disabled, unrelated = [user.id for user in users]
    db.add_all([Subscription(user_id=user_id, section=section)
                for user_id, section in ((actor, "calendar"), (subscriber, "calendar"), (subscriber, "services"),
                                         (disabled, "services"), (unrelated, "worship"))])
    db.flush()
    emit(db, actor, "services", "service_created", "series", 42)
    [notice] = list(db.scalars(select(Notice)))
    assert (notice.user_id, notice.kind, notice.target_id) == (subscriber, "service_created", 42)


def test_sermon_draft_ownership_never_allows_reassignment_of_someone_elses_private_notes():
    from src.app.sermons.models import Sermon
    from src.app.sermons.service import can_link, display_name

    author = SimpleNamespace(id=1, person_id=2)
    stranger = SimpleNamespace(id=3, person_id=4)
    sermon = Sermon(created_by_user_id=1)
    assert can_link(author, sermon)
    assert not can_link(stranger, sermon)
    sermon.manuscript = "Private drafting in progress"
    assert not can_link(author, sermon)
    assert not can_link(stranger, sermon)
    sermon.preacher_id = author.person_id
    assert can_link(author, sermon)
    assert not can_link(stranger, sermon)
    assert display_name(SimpleNamespace(first_name="Robert", last_name="Example", preferred_name="Rob")) == "Rob Example"


def test_sermon_series_conflict_and_stale_edits_preserve_saved_sermon(portal):
    from src.app.sermons import router

    client, _, _, _ = portal
    client.app.include_router(router.router)
    admin, _ = sign_in(client, "admin@example.com")
    series = client.post("/sermons/series", headers=admin, json={"name": "  Advent  "})
    assert series.status_code == 201, series.text
    assert series.json()["name"] == "Advent"
    duplicate = client.post("/sermons/series", headers=admin, json={"name": "advent"})
    assert duplicate.status_code == 409
    assert len(client.get("/sermons/series", headers=admin).json()) == 1

    created = client.post("/sermons", headers=admin, json={"title": "Hope", "series_id": series.json()["id"]})
    assert created.status_code == 201, created.text
    initial = created.json()
    url = f"/sermons/{initial['id']}"
    edit = client.request("PUT", url, headers=admin, json={"title": "Hope renewed", "revision": initial["revision"]})
    assert edit.status_code == 200
    assert edit.json()["revision"] == initial["revision"] + 1
    stale = client.request("PUT", url, headers=admin, json={"title": "Stale change", "revision": initial["revision"]})
    assert stale.status_code == 409
    assert client.get(url, headers=admin).json()["title"] == "Hope renewed"


def test_sermon_marked_share_ready_keeps_private_notes_and_image_authorized(portal, monkeypatch):
    from src.app.domain_events import registry
    from src.app.sermons import router

    emitted = []
    monkeypatch.setattr(registry, "publish", lambda db, kind, **ids: emitted.append((kind, ids)))

    client, _, _, _ = portal
    client.app.include_router(router.router)
    admin, _ = sign_in(client, "admin@example.com")
    other, _ = sign_in(client, "maya@example.com")
    created = client.post("/sermons", headers=admin, json={"title": "Public sharing preparation"})
    assert created.status_code == 201, created.text
    url = f"/sermons/{created.json()['id']}"
    notes = client.request("PUT", url + "/private-notes", headers=admin, json={"outline": "Local-only material"})
    assert notes.status_code == 200 and notes.headers["cache-control"] == "private, no-store"
    status = client.request("PUT", url + "/share-status", headers=admin, json={"ready": True})
    assert status.status_code == 200 and status.json()["share_ready"]
    assert client.request("PUT", url + "/share-status", headers=admin, json={"ready": True}).status_code == 200
    assert [key for key, _ in emitted] == ["sermon.created", "sermon.share_ready"]
    assert all(ids["entity_id"] == created.json()["id"] and ids["scope_id"] is None for _, ids in emitted)
    assert "Local-only material" not in status.text
    assert client.get(url + "/image", headers=admin).status_code == 404
    for suffix in ("", "/private-notes", "/image"):
        assert client.get(url + suffix).status_code == 401
        assert client.get(url + suffix, headers=other).status_code == 403


def test_custom_field_editor_can_rename_and_reorder_existing_options(db):
    from src.app.customfields.daos.customFieldDAO import CustomFieldDAO
    from src.app.customfields.models.fields import CreateCustomField, CustomFieldValueInput, UpdateCustomField
    from src.app.customfields.services.customFieldService import CustomFieldService

    person = Person(first_name="Test", last_name="Volunteer")
    db.add(person)
    db.commit()
    fields = CustomFieldService(CustomFieldDAO(db))
    saved = fields.create(CreateCustomField(name="Shirt size", field_type="single_select", options=[
        {"value": "S", "label": "Small", "display_order": 0},
        {"value": "M", "label": "Medium", "display_order": 1},
    ]))
    fields.set_values("person", person.id, [CustomFieldValueInput(field_id=saved.id, value="M")])
    updated = fields.update(saved.id, UpdateCustomField(options=[
        {"value": "M", "label": "Adult Medium", "display_order": 0},
        {"value": "L", "label": "Large", "display_order": 1},
    ]))
    assert [(o.id, o.value, o.label, o.display_order) for o in updated.options if o.value == "M"] == [
        (saved.options[1].id, "M", "Adult Medium", 0)
    ]
    assert {o.value for o in updated.options} == {"M", "L"}
    assert fields.values_for("person", person.id)[0].value == "M"
    with pytest.raises(CustomFieldValidationError, match="must be unique"):
        fields.update(saved.id, UpdateCustomField(options=[{"value": "M"}, {"value": "M"}]))
    assert fields.get(saved.id).options == updated.options


def test_church_setup_allows_null_optional_contacts_but_rejects_malformed_non_empty_contacts(portal):
    from fastapi import Depends

    from src.app.access.policy import enforce_access
    from src.app.church.routers import church

    client, _, _, _ = portal
    client.app.include_router(church.router, dependencies=[Depends(enforce_access)])
    client.app.dependency_overrides[MediaService] = lambda: None
    admin, _ = sign_in(client, "admin@example.com")
    other, _ = sign_in(client, "maya@example.com")
    valid = {"name": "Example chapel", "website": None, "email": None, "phone": None}
    assert client.post("/church", headers=other, json=valid).status_code == 403
    malformed = client.post("/church", headers=admin, json={
        **valid, "website": "not a website", "email": "not an email",
    })
    assert malformed.status_code == 422, malformed.text
    assert {issue["loc"][-1] for issue in malformed.json()["detail"]} == {"website", "email"}
    assert client.get("/church/identity", headers=admin).status_code == 404
    created = client.post("/church", headers=admin, json=valid)
    assert created.status_code == 201, created.text
    assert all(created.json()[key] is None for key in ("website", "email", "phone"))
    assert client.get("/church/identity", headers=admin).json() == {"name": "Example chapel"}


def test_import_responses_keep_validation_messages_but_not_internal_errors(db, monkeypatch):
    dao = ImportDAO(db)
    imports = ImportService(db, dao, PeopleFactory(), None, None)
    bundle = ImportBundle(source="test", people=[{"external_id": "one"}])
    result = imports.import_bundle(bundle)
    assert result["people"]["errors"][0]["message"] == "A person import needs a name"

    private_message = "internal diagnostic marker"

    def fail(source, record):
        raise RuntimeError(private_message)

    monkeypatch.setattr(imports, "_upsert_person", fail)
    result = imports.import_bundle(bundle)
    expected = "Could not import this row. Check its data and try again."
    assert result["people"]["errors"] == [{"external_id": "one", "message": expected}]
    assert private_message not in str([r.message for r in dao.list_errors("test")])

    # Simulate an error saved before the fix: the history response still hides it.
    dao.add_error("test", "person", "old", private_message, {})
    db.commit()
    history = {row["external_id"]: row["message"] for row in imports.errors("test")}
    assert history["old"] == expected


@pytest.mark.parametrize(("value", "valid"), [
    ("  Member+updates@example.org  ", True),
    ("member@host", False),
    ("member@two words.org", False),
    ("member@" + "example" * 40 + ".org", False),
])
def test_custom_email_checks_shape_and_length(value, valid):
    if valid:
        assert normalise_custom_value("email", value)["value_text"] == value.strip()
    else:
        with pytest.raises(CustomFieldValidationError, match="email address"):
            normalise_custom_value("email", value)


def test_elvanto_http_responses_expose_only_public_import_messages(portal, monkeypatch):
    from fastapi import Depends
    from src.app.access.policy import enforce_access
    from src.app.imports.routers.importer import router
    from src.app.imports.services.importService import ImportProblem, ImportRowError

    client, engine, *_ = portal
    client.app.include_router(router, dependencies=[Depends(enforce_access)])
    admin, _ = sign_in(client, "admin@example.com")
    outsider, _ = sign_in(client, "maya@example.com")
    diagnostic = "private diagnostic marker"
    fallback = "Could not import this row. Check its data and try again."
    missing_name = "A person import needs a name"

    with Session(engine) as session:
        dao = ImportDAO(session)
        dao.add_error("sample", "person", "legacy-private", diagnostic, {})
        dao.add_error("sample", "person", "legacy-public", missing_name, {})
        session.commit()

    def validation_failure(self, source, record, *, actor_user_id=None):
        # Only the enum reason controls public output, even if an exception
        # renders as an unrelated, otherwise approved message.
        class NoisyValidationError(ImportRowError):
            def __str__(self):
                return "Unknown person"

        if record.external_id == "expected":
            raise NoisyValidationError(ImportProblem.PERSON_NAME_REQUIRED)
        raise RuntimeError(diagnostic)

    monkeypatch.setattr(ImportService, "_upsert_person", validation_failure)
    posted = client.post("/imports/elvanto", headers=admin, json={"source": "sample", "people": [
        {"external_id": "expected"}, {"external_id": "unexpected"},
    ]})
    assert posted.status_code == 200, posted.text
    assert posted.json()["people"]["errors"] == [
        {"external_id": "expected", "message": missing_name},
        {"external_id": "unexpected", "message": fallback},
    ]
    history = client.get("/imports/errors", headers=admin, params={"source": "sample"})
    assert history.status_code == 200, history.text
    assert {row["external_id"]: row["message"] for row in history.json()} == {
        "expected": missing_name, "unexpected": fallback,
        "legacy-private": fallback, "legacy-public": missing_name,
    }
    assert diagnostic not in posted.text + history.text
    assert client.get("/imports/errors", headers=outsider).status_code == 403
