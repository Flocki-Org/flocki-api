import datetime
from datetime import timedelta
from decimal import Decimal

from sqlalchemy import String as SqlString
from sqlalchemy import and_, extract, false, func, or_, select, cast

from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldValue
from src.app.departments.organisation import group_members, member_ids
from src.app.people.models.database import models
from src.app.people.models.search import DATE_RANGES, TEXT_MATCHES


def years_ago(years: int, today: datetime.date) -> datetime.date:
    try:
        return today.replace(year=today.year - years)
    except ValueError:
        return today.replace(year=today.year - years, month=2, day=28)


def apply_people_filters(query, filters):
    person = models.Person
    if filters.first_name:
        query = query.filter(person.first_name.ilike(f"%{filters.first_name}%"))
    if filters.preferred_name:
        query = query.filter(person.preferred_name.ilike(f"%{filters.preferred_name}%"))
    if filters.last_name:
        query = query.filter(person.last_name.ilike(f"%{filters.last_name}%"))
    if filters.full_name:
        combined = func.lower(
            func.coalesce(person.first_name, "")
            + " "
            + func.coalesce(person.preferred_name, "")
            + " "
            + func.coalesce(person.middle_name, "")
            + " "
            + func.coalesce(person.last_name, "")
        )
        for word in filters.full_name.lower().split():
            query = query.filter(combined.contains(word, autoescape=True))
    if filters.email:
        term = f"%{filters.email}%"
        query = query.filter(or_(
            person.email.ilike(term),
            person.emails.any(models.PersonEmail.email.ilike(term)),
        ))
    if filters.phone:
        term = f"%{filters.phone}%"
        query = query.filter(or_(
            person.mobile_number.ilike(term),
            person.phones.any(models.PersonPhone.number.ilike(term)),
        ))
    if filters.gender:
        query = query.filter(person.gender == filters.gender)
    if filters.marital_status:
        query = query.filter(person.marital_status == filters.marital_status)
    today = datetime.date.today()
    if filters.age_min is not None:
        query = query.filter(person.date_of_birth <= years_ago(filters.age_min, today))
    if filters.age_max is not None:
        query = query.filter(person.date_of_birth > years_ago(filters.age_max + 1, today))
    if filters.date_of_birth:
        query = query.filter(person.date_of_birth == filters.date_of_birth)
    if filters.birthday_month:
        query = query.filter(extract("month", person.date_of_birth) == filters.birthday_month)
    if filters.membership_status:
        query = query.filter(person.membership_status == filters.membership_status)
    if filters.lifecycle_status == "unknown":
        query = query.filter(or_(person.lifecycle_status.is_(None), person.lifecycle_status == "unknown"))
    elif filters.lifecycle_status:
        query = query.filter(person.lifecycle_status == filters.lifecycle_status)
    if filters.archived is True:
        query = query.filter(person.lifecycle_status == "archived")
    elif filters.archived is False:
        query = query.filter(or_(person.lifecycle_status.is_(None), person.lifecycle_status != "archived"))
    if filters.category_ids:
        query = query.filter(
            person.category_links.any(models.PersonCategoryLink.category_id.in_(filters.category_ids))
        )
    if filters.household_id:
        query = query.filter(person.households.any(models.Household.id == filters.household_id))
    if filters.group_id:
        query = query.filter(person.id.in_(group_members(filters.group_id)))
    if filters.department_id:
        query = query.filter(person.id.in_(member_ids(filters.department_id)))
    for name in TEXT_MATCHES:
        value = (getattr(filters, name) or "").strip()
        if value:
            query = query.filter(func.lower(getattr(person, name)) == value.casefold())
    for name in DATE_RANGES:
        column = getattr(person, name)
        if getattr(filters, f"{name}_from") is not None:
            query = query.filter(column >= getattr(filters, f"{name}_from"))
        if getattr(filters, f"{name}_to") is not None:
            query = query.filter(column <= getattr(filters, f"{name}_to"))
    if filters.service_type_id:
        query = query.filter(person.id.in_(select(models.PersonServiceType.person_id).where(
            models.PersonServiceType.service_type_id == filters.service_type_id)))
    if filters.custom_field_id and any(value is not None for value in (
            filters.custom_field_value, filters.custom_field_min, filters.custom_field_max)):
        query = query.filter(person.id.in_(
            select(CustomFieldValue.entity_id)
            .join(CustomFieldDefinition, CustomFieldDefinition.id == CustomFieldValue.field_id)
            .where(
                CustomFieldValue.entity_type == "person",
                CustomFieldValue.field_id == filters.custom_field_id,
                custom_value_match(filters.custom_field_value, filters.custom_field_min, filters.custom_field_max),
            )
        ))
    return apply_sort(query, filters)


def _parsed(parse, value):
    if value is None or not str(value).strip():
        return None
    try:
        return parse(str(value).strip())
    except (ArithmeticError, ValueError):
        return _INVALID


_INVALID = object()
_TRUE = {"true", "yes", "1", "y"}
_FALSE = {"false", "no", "0", "n"}


def _boolean(value):
    lowered = value.casefold()
    if lowered in _TRUE | _FALSE:
        return lowered in _TRUE
    raise ValueError(value)


def _between(column, parse, value, low, high):
    """Exact value, or an inclusive range. A value that does not parse matches nothing."""
    bounds = [(_parsed(parse, value), column.__eq__), (_parsed(parse, low), column.__ge__), (_parsed(parse, high), column.__le__)]
    if any(bound is _INVALID for bound, _ in bounds):
        return false()
    clauses = [compare(bound) for bound, compare in bounds if bound is not None]
    return and_(*clauses) if clauses else false()


def custom_value_match(value, low, high):
    """Match by the field's own type: text contains, option equals, yes or no, and number or date ranges."""
    field_type = CustomFieldDefinition.field_type
    branches = [
        and_(field_type == "number", _between(CustomFieldValue.value_number, int, value, low, high)),
        and_(field_type == "decimal", _between(CustomFieldValue.value_decimal, Decimal, value, low, high)),
        and_(field_type == "date", _between(CustomFieldValue.value_date, datetime.date.fromisoformat, value, low, high)),
    ]
    if value is not None and str(value).strip():
        text = str(value).strip()
        flag = _parsed(_boolean, text)
        branches += [
            and_(field_type.in_(("text", "long_text", "url", "email", "phone")),
                 CustomFieldValue.value_text.ilike(f"%{text}%")),
            and_(field_type == "single_select", CustomFieldValue.value_text == text),
            and_(field_type == "multi_select", cast(CustomFieldValue.value_json, SqlString).contains(f'"{text}"')),
            and_(field_type == "boolean", CustomFieldValue.value_bool.is_(flag) if flag is not _INVALID else false()),
            # Fields of an unknown type keep the earlier loose text match.
            and_(field_type.not_in(("text", "long_text", "url", "email", "phone", "single_select", "multi_select",
                                    "boolean", "number", "decimal", "date")),
                 or_(CustomFieldValue.value_text.ilike(f"%{text}%"),
                     cast(CustomFieldValue.value_json, SqlString).ilike(f"%{text}%"))),
        ]
    return or_(*branches)


def apply_sort(query, filters):
    person = models.Person
    columns = {
        "last_name": person.last_name,
        "first_name": person.first_name,
        "preferred_name": person.preferred_name,
        "date_of_birth": person.date_of_birth,
        "registered_date": person.registered_date,
        "id": person.id,
    }
    column = columns.get(filters.sort or "last_name", person.last_name)
    ordered = column.desc() if filters.direction == "desc" else column.asc()
    return query.order_by(ordered, person.id.asc())


def month_day_filter(column, start: datetime.date, days: int):
    clauses = []
    for offset in range(days + 1):
        day = start + timedelta(days=offset)
        clauses.append(and_(extract("month", column) == day.month, extract("day", column) == day.day))
    return or_(*clauses)


def exclude_closed_records(query):
    person = models.Person
    return query.filter(or_(
        person.lifecycle_status.is_(None),
        person.lifecycle_status.notin_(["archived", "deceased"]),
    ))
