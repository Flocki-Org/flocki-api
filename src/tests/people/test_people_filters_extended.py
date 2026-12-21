import datetime
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldValue
from src.app.people.daos.peopleQuery import apply_people_filters
from src.app.people.models.database.models import Person, PersonServiceType, ServiceType
from src.app.people.models.search import PeopleSearchFilters
from src.tests.people.test_directory_tools import VIEWS, signed_in
from src.tests.users.test_account_lifecycle import portal  # noqa: F401


def names(db, **filters):
    query = apply_people_filters(select(Person), PeopleSearchFilters(**filters))
    return sorted(person.first_name for person in db.scalars(query))


def test_new_directory_filters_match_by_field_type(portal):
    _, engine, (_, lydia, maya, noah), _ = portal
    with Session(engine) as db:
        people = {person.first_name: person for person in db.scalars(select(Person))}
        people["Lydia"].member_since = datetime.date(2019, 3, 1)
        people["Lydia"].preferred_language = "Zulu"
        people["Maya"].member_since = datetime.date(2023, 3, 1)
        people["Maya"].volunteer_status = "Active"
        people["Noah"].school_grade = "Grade 7"
        serving = ServiceType(name="Ushering")
        db.add(serving)
        db.flush()
        db.add(PersonServiceType(person_id=noah, service_type_id=serving.id))
        fields = {kind: CustomFieldDefinition(name=kind, field_type=kind, entity_type="person")
                  for kind in ("text", "number", "decimal", "date", "boolean", "single_select", "multi_select")}
        db.add_all(fields.values())
        db.flush()
        values = [
            ("text", lydia, dict(value_text="Loves hiking")),
            ("number", lydia, dict(value_number=5)), ("number", maya, dict(value_number=12)),
            ("decimal", maya, dict(value_decimal=Decimal("2.5"))),
            ("date", noah, dict(value_date=datetime.date(2024, 6, 1))),
            ("boolean", lydia, dict(value_bool=True)), ("boolean", maya, dict(value_bool=False)),
            ("single_select", lydia, dict(value_text="red")), ("single_select", maya, dict(value_text="dark red")),
            ("multi_select", noah, dict(value_json=["blue", "green"])),
        ]
        for kind, person, value in values:
            db.add(CustomFieldValue(field_id=fields[kind].id, entity_type="person", entity_id=person, **value))
        db.commit()
        ids = {kind: field.id for kind, field in fields.items()}

        assert names(db, member_since_from=datetime.date(2020, 1, 1)) == ["Maya"]
        assert names(db, member_since_to=datetime.date(2020, 1, 1)) == ["Lydia"]
        assert names(db, preferred_language="zulu") == ["Lydia"]
        assert names(db, volunteer_status="active") == ["Maya"]
        assert names(db, school_grade="Grade 7") == ["Noah"]
        assert names(db, service_type_id=serving.id) == ["Noah"]
        assert names(db, custom_field_id=ids["text"], custom_field_value="hik") == ["Lydia"]
        assert names(db, custom_field_id=ids["number"], custom_field_value="12") == ["Maya"]
        assert names(db, custom_field_id=ids["number"], custom_field_min="6") == ["Maya"]
        assert names(db, custom_field_id=ids["number"], custom_field_min="1", custom_field_max="10") == ["Lydia"]
        assert names(db, custom_field_id=ids["number"], custom_field_value="twelve") == []
        assert names(db, custom_field_id=ids["decimal"], custom_field_max="3") == ["Maya"]
        assert names(db, custom_field_id=ids["date"], custom_field_min="2024-01-01") == ["Noah"]
        assert names(db, custom_field_id=ids["date"], custom_field_min="not a date") == []
        assert names(db, custom_field_id=ids["boolean"], custom_field_value="yes") == ["Lydia"]
        assert names(db, custom_field_id=ids["boolean"], custom_field_value="false") == ["Maya"]
        assert names(db, custom_field_id=ids["single_select"], custom_field_value="red") == ["Lydia"]
        assert names(db, custom_field_id=ids["multi_select"], custom_field_value="green") == ["Noah"]
        assert names(db, custom_field_id=ids["multi_select"], custom_field_value="gre") == []


def test_saved_views_keep_the_new_filters(portal):
    client, _, _, maya = signed_in(portal, ("people.view",))
    filters = {"householdId": 3, "gender": "female", "maritalStatus": "married", "baptismStatus": "baptised",
               "baptismDateFrom": "2020-01-01", "baptismDateTo": "2021-01-01", "memberSinceFrom": "2019-01-01",
               "dateJoinedTo": "2024-12-31", "volunteerStatus": "active", "serviceTypeId": 2, "schoolGrade": "7",
               "preferredLanguage": "Zulu", "nationality": "Kenyan", "customFieldId": 4, "customFieldValue": "yes",
               "customFieldMin": "1", "customFieldMax": "9"}
    saved = client.post(VIEWS, headers=maya, json={"name": "Everything", "settings": {"filters": filters}})
    assert saved.status_code == 201, saved.text
    stored = saved.json()["settings"]["filters"]
    assert {key: stored[key] for key in filters} == filters
    backwards = {"filters": {"memberSinceFrom": "2024-01-01", "memberSinceTo": "2023-01-01"}}
    assert client.post(VIEWS, headers=maya, json={"name": "Backwards", "settings": backwards}).status_code == 422
    assert client.post(VIEWS, headers=maya, json={"name": "Unknown", "settings": {"filters": {"shoeSize": 9}}}
                       ).status_code == 422
