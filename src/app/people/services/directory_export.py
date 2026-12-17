"""Export only explicitly allowed directory fields, never the full profile."""
import csv
import io

from sqlalchemy.orm import load_only, selectinload

from src.app.people.daos.peopleQuery import apply_people_filters
from src.app.people.models.database.models import PeopleCategory, Person, PersonCategoryLink
from src.app.utils.spreadsheet import spreadsheet_text

EXPORT_LIMIT = 20_000
HEADERS = {
    "firstName": "First name",
    "lastName": "Last name",
    "preferredName": "Preferred name",
    "lifecycleStatus": "Status",
    "membershipStatus": "Membership status",
    "email": "Email",
    "mobileNumber": "Mobile number",
    "registeredDate": "Registered date",
    "categories": "Categories",
}
FIELDS = {
    "firstName": Person.first_name,
    "lastName": Person.last_name,
    "preferredName": Person.preferred_name,
    "lifecycleStatus": Person.lifecycle_status,
    "membershipStatus": Person.membership_status,
    "email": Person.email,
    "mobileNumber": Person.mobile_number,
    "registeredDate": Person.registered_date,
}


class ExportTooLarge(Exception):
    pass


def _cell(person, column):
    if column == "categories":
        names = [link.category.name for link in person.category_links if link.category]
        return "; ".join(sorted(names, key=str.casefold))
    value = getattr(person, FIELDS[column].key)
    return "" if value is None else str(value)


def export_people(db, filters, columns):
    selected_fields = [FIELDS[key] for key in columns if key in FIELDS]
    options = [load_only(Person.id, *selected_fields, raiseload=True)]
    if "categories" in columns:
        options.append(selectinload(Person.category_links).selectinload(PersonCategoryLink.category)
                       .load_only(PeopleCategory.name, raiseload=True))
    query = apply_people_filters(db.query(Person).options(*options), filters)
    rows = query.limit(EXPORT_LIMIT + 1).all()
    if len(rows) > EXPORT_LIMIT:
        raise ExportTooLarge

    buffer = io.StringIO(newline="")
    # User-entered fields pass through spreadsheet_text before reaching the writer.
    writer = csv.writer(buffer)  # nosemgrep: use-defusedcsv
    writer.writerow([HEADERS[key] for key in columns])
    writer.writerows([spreadsheet_text(_cell(person, key)) for key in columns] for person in rows)
    return buffer.getvalue()
