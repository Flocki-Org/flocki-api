from sqlalchemy import select

from src.app.church.models.database.models import Church
from src.app.groups.models.database.models import Group
from src.app.people.models.database.models import Address, PeopleAddress, Person
from src.app.venues.models import Venue, group_venues
from src.app.venues.types import VenueView

CHURCH_VENUE_ID = 0
ONLINE_VENUE_ID = -1
BUILTINS = {CHURCH_VENUE_ID: "church", ONLINE_VENUE_ID: "online"}


def format_address(address):
    if address is None:
        return None
    street = " ".join(filter(None, (address.street_number, address.street)))
    return ", ".join(filter(None, (
        address.unit, address.building, address.complex, street, address.suburb,
        address.city, address.province, address.postal_code, address.country,
    ))) or None


def church_venue(db):
    church = db.scalar(select(Church).order_by(Church.id).limit(1))
    return VenueView(id=CHURCH_VENUE_ID, name="Church", address_source="church",
                     address=format_address(church.address) if church else None)


def online_venue():
    return VenueView(id=ONLINE_VENUE_ID, name="Online", address_source="online")


def home_address(db, person_id):
    if person_id is None:
        return None
    person = db.get(Person, person_id)
    if person is None or person.archived_at is not None:
        return None
    link = db.scalar(select(PeopleAddress).join(Address).where(
        PeopleAddress.person_id == person.id, Address.type == "home",
    ).order_by(PeopleAddress.id).limit(1))
    if link:
        return format_address(link.address)
    return next((value for household in sorted(person.households, key=lambda row: row.id)
                 if (value := format_address(household.address))), None)


def venue_view(db, row, *, read_home=False):
    person = row.address_source == "person"
    address = row.address
    if row.address_source == "church":
        address = church_venue(db).address
    elif person:
        address = home_address(db, row.person_id) if read_home else None
    return VenueView(
        id=row.id, name=row.name, address_source=row.address_source, has_image=bool(row.has_image),
        address=address,
        person_id=row.person_id if person and read_home else None,
    )


def allowed_for_group(db, venue_id, group_id):
    if venue_id is None or venue_id == CHURCH_VENUE_ID:
        return True
    if venue_id == ONLINE_VENUE_ID:
        group = db.get(Group, group_id) if group_id is not None else None
        return group_id is None or bool(group and group.allow_online_venue)
    if group_id is None:
        return db.get(Venue, venue_id) is not None
    return db.scalar(select(group_venues.c.venue_id).where(
        group_venues.c.group_id == group_id, group_venues.c.venue_id == venue_id,
    )) is not None


def group_venue_rows(db, venue_ids):
    ids = set(venue_ids) - BUILTINS.keys()
    if not ids:
        return []
    rows = list(db.scalars(select(Venue).where(Venue.id.in_(ids)).order_by(Venue.id)))
    if len(rows) != len(ids):
        raise ValueError("Choose venues from the venue catalogue")
    return rows
