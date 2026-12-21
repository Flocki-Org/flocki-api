"""Pins for people and venues on address maps.

Only viewers allowed to see addresses get a home's point or street. Other viewers get the
approximate area cell for a home, and exact pins only for places that are not a home.
"""
import datetime
import math

from sqlalchemy import select

from src.app.church.models.database.models import Church
from src.app.people.models.database.models import Address, PeopleAddress, Person
from src.app.venues.models import Venue
from src.app.venues.service import CHURCH_VENUE_ID, ONLINE_VENUE_ID, format_address

UNPLACED_REASONS = {
    None: "No coordinates yet",
    "pending": "No coordinates yet",
    "unmatched": "The address could not be found on the map",
    "failed": "The address lookup failed",
}
HIDDEN_HOME = "Private home"


def person_name(person):
    return " ".join(filter(None, (person.first_name, person.last_name)))


def first_home(person):
    for link in sorted(person.addresses, key=lambda row: (not row.is_primary, row.id)):
        if link.address and link.address.type == "home":
            return link.address
    for household in sorted(person.households, key=lambda row: row.id):
        if household.address:
            return household.address
    return None


def point(row):
    if row is None or row.latitude is None or row.longitude is None:
        return None
    lat, lng = float(row.latitude), float(row.longitude)
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    return lat, lng


def area_cell(latitude, longitude):
    if latitude is None or longitude is None:
        return None
    lat, lng = float(latitude), float(longitude)
    if not (-85 <= lat <= 85 and -180 <= lng < 180):
        return None
    # Fixed cells, shared across groups. Report only the cell, never a home's point.
    return math.floor(lat * 100), math.floor(lng * 100)


def address_text(row):
    return row.address if isinstance(row, Venue) else format_address(row)


def unplaced_reason(row):
    if row is None:
        return "No address"
    return UNPLACED_REASONS.get(row.geocode_status, UNPLACED_REASONS[None])


def placed(person):
    return point(first_home(person)) is not None


def people_pins(people):
    """Several people at one address share a pin."""
    pins, unplaced = {}, []
    for person in people:
        home = first_home(person)
        where = point(home)
        if where is None:
            unplaced.append({"id": person.id, "name": person_name(person),
                             "reason": "No home address" if home is None else unplaced_reason(home)})
            continue
        pin = pins.setdefault((round(where[0], 6), round(where[1], 6)), {
            "latitude": where[0], "longitude": where[1], "address": format_address(home), "names": [], "person_ids": [],
        })
        pin["names"].append(person_name(person))
        pin["person_ids"].append(person.id)
    return sorted(pins.values(), key=lambda pin: (pin["latitude"], pin["longitude"])), unplaced


def home_address_row(db, person_id):
    if person_id is None:
        return None
    person = db.get(Person, person_id)
    if person is None or person.archived_at is not None:
        return None
    link = db.scalar(select(PeopleAddress).join(Address).where(
        PeopleAddress.person_id == person.id, Address.type == "home",
    ).order_by(PeopleAddress.id).limit(1))
    if link:
        return link.address
    return next((household.address for household in sorted(person.households, key=lambda row: row.id)
                 if household.address), None)


class VenueLayer:
    """Collects venue pins. Online and free-text locations are listed, never pinned."""

    def __init__(self, db, exact):
        self.db = db
        self.exact = exact
        self.pins = {}
        self.areas = {}
        self.unplaced = {}
        self.rotating = []
        self.list_only = []
        self._church = None

    def church_address(self):
        if self._church is None:
            church = self.db.scalar(select(Church).order_by(Church.id).limit(1))
            self._church = (church.address if church else None,)
        return self._church[0]

    def _pin(self, key, *, venue_id, name, source, row, home, use=None):
        """`row` holds the coordinates and the address. `use` describes the series using it."""
        where = point(row)
        hidden = home and not self.exact
        label = HIDDEN_HOME if hidden else name
        if where is None:
            entry = self.unplaced.setdefault(key, {"id": None if hidden else venue_id, "name": label, "source": source,
                                                   "reason": unplaced_reason(row) if row is not None or not hidden
                                                   else "No coordinates yet", "series": []})
        elif hidden:
            south_west = area_cell(*where)
            if south_west is None:
                return
            entry = self.areas.setdefault(south_west, {"south": south_west[0] / 100, "west": south_west[1] / 100,
                                                       "names": [], "series": []})
            if label not in entry["names"]:
                entry["names"].append(label)
        else:
            entry = self.pins.setdefault(key, {
                "id": venue_id, "name": name, "source": source, "home": home,
                "latitude": where[0], "longitude": where[1], "address": address_text(row), "series": [],
            })
        if use is not None and use not in entry["series"]:
            entry["series"].append(use)

    def add_venue(self, venue_id, name, use=None):
        if venue_id == ONLINE_VENUE_ID:
            self.list_only.append({"name": "Online", "detail": use["title"] if use else None,
                                   "series_id": use["id"] if use else None})
        elif venue_id == CHURCH_VENUE_ID:
            self._pin(("venue", 0), venue_id=0, name="Church", source="church", row=self.church_address(), home=False, use=use)
        else:
            venue = self.db.get(Venue, venue_id)
            if venue is None:
                return
            if venue.address_source == "person":
                self._pin(("venue", venue.id), venue_id=venue.id, name=venue.name, source="person",
                          row=home_address_row(self.db, venue.person_id), home=True, use=use)
            elif venue.address_source == "church":
                self._pin(("venue", venue.id), venue_id=venue.id, name=venue.name, source="church",
                          row=self.church_address(), home=False, use=use)
            else:
                self._pin(("venue", venue.id), venue_id=venue.id, name=venue.name, source="manual", row=venue,
                          home=False, use=use)

    def add_occurrence(self, view):
        use = {"id": view.series_id, "title": view.title, "date": view.date.isoformat(), "group_id": view.group_id}
        if view.venue_mode == "rotating":
            confirmed = view.venue if view.venue_override and view.venue is not None else None
            self.rotating.append({
                "series_id": view.series_id, "series_title": view.title, "date": use["date"],
                "confirmed": {"id": confirmed.id, "name": self._name(confirmed)} if confirmed else None,
                "venues": [{"id": venue.id, "name": self._name(venue)} for venue in view.possible_venues
                           if confirmed is None or venue.id != confirmed.id],
            })
            if confirmed is not None:
                self.add_venue(confirmed.id, confirmed.name, use)
            return
        if view.venue is not None:
            self.add_venue(view.venue.id, view.venue.name, use)
        elif view.location.address is not None:
            address = self.db.get(Address, view.location.address.id)
            self._pin(("address", view.location.address.id), venue_id=None,
                      name=view.location.venue or format_address(address) or "Address", source="address",
                      row=address, home=address is not None and address.type == "home", use=use)
        elif view.location.venue or view.location.online_url:
            self.list_only.append({"name": view.location.venue or "Online", "detail": view.title, "series_id": view.series_id})
        else:
            self.unplaced.setdefault(("series", view.series_id), {
                "id": None, "name": view.title, "source": None, "reason": "No venue", "series": [use]})

    def _name(self, venue):
        return HIDDEN_HOME if venue.address_source == "person" and not self.exact else venue.name

    def add_series(self, series_ids, *, days):
        """The venue of each series' next date, within `days` from today."""
        if not series_ids:
            return
        from src.app.events.daos.eventDAO import EventDAO
        from src.app.events.services.eventService import EventService

        today = datetime.date.today()
        seen = set()
        for view in EventService(EventDAO(self.db)).list_occurrences(today, today + datetime.timedelta(days=days),
                                                                     include_cancelled=False):
            if view.series_id in series_ids and view.series_id not in seen:
                seen.add(view.series_id)
                self.add_occurrence(view)

    def add_catalogue(self):
        self.add_venue(CHURCH_VENUE_ID, "Church")
        for venue_id, name in self.db.execute(select(Venue.id, Venue.name).order_by(Venue.name, Venue.id)):
            self.add_venue(venue_id, name)

    def result(self):
        for entry in [*self.pins.values(), *self.areas.values(), *self.unplaced.values()]:
            entry["series_title"] = ", ".join(use["title"] for use in entry["series"]) or None
        return {
            "venues": sorted(self.pins.values(), key=lambda pin: (pin["name"].casefold(), pin["id"] or 0)),
            "venue_areas": [self.areas[key] for key in sorted(self.areas)],
            "unplaced_venues": sorted(self.unplaced.values(), key=lambda row: row["name"].casefold()),
            "rotating_venues": self.rotating,
            "list_only": self.list_only,
        }


def empty_venues():
    return {"venues": [], "venue_areas": [], "unplaced_venues": [], "rotating_venues": [], "list_only": []}
