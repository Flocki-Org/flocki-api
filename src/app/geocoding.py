"""Street-level coordinates for saved addresses and manual venues.

Saving an address or a manual venue without coordinates marks it pending. A background
worker looks pending records up soon after the commit, and slowly backfills older records
that have never been looked up. Lookups are throttled and capped per day.

geocode_status:
  None       never looked up; the backfill picks it up if it has no coordinates
  pending    saved or changed without coordinates
  supplied   the coordinates came with the save, from the address search
  found      looked up here, at street or building level
  unmatched  no street or building level match; retried only after the address changes
  failed     the provider kept failing; retried only after the address changes

A city, suburb or postcode match is never stored, so a map never shows it as a house pin.
"""
from __future__ import annotations

import datetime
import logging
import threading
import time

import requests
from sqlalchemy import case, event, inspect, or_, select
from sqlalchemy.orm import Session

from src.app.config import settings
from src.app.people.models.database.models import Address, Household
from src.app.venues.models import Venue

logger = logging.getLogger(__name__)

SEARCH_URL = "https://api.geoapify.com/v1/geocode/search"
LOCATION_PARTS = ("building", "unit", "street_number", "street", "complex", "suburb", "city", "province", "country",
                  "postal_code")
EXACT_TYPES = {"building", "amenity"}
MAX_ATTEMPTS = 6
BATCH_SIZE = 25
BACKFILL_INTERVAL_SECONDS = 600
FIRST_RUN_DELAY_SECONDS = 30


class ProviderUnavailable(Exception):
    """Try this record again later."""


class ProviderPaused(Exception):
    """Stop every lookup for a while: rate limit, quota or a rejected key."""

    def __init__(self, seconds):
        super().__init__(f"Geocoding paused for {seconds} seconds")
        self.seconds = seconds


def _now():
    return datetime.datetime.now(datetime.UTC).replace(tzinfo=None)


class _Throttle:
    def __init__(self):
        self.lock = threading.Lock()
        self.last = 0.0
        self.day = None
        self.count = 0
        self.paused_until = None

    def take(self):
        with self.lock:
            now = _now()
            if self.paused_until and now < self.paused_until:
                raise ProviderPaused(int((self.paused_until - now).total_seconds()))
            if self.day != now.date():
                self.day, self.count = now.date(), 0
            if self.count >= settings.flocki_geocode_daily_limit:
                tomorrow = datetime.datetime.combine(now.date() + datetime.timedelta(days=1), datetime.time())
                raise ProviderPaused(int((tomorrow - now).total_seconds()))
            wait = self.last + 1 / max(settings.flocki_geocode_requests_per_second, 0.01) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self.last = time.monotonic()
            self.count += 1

    def pause(self, seconds):
        with self.lock:
            self.paused_until = _now() + datetime.timedelta(seconds=seconds)


throttle = _Throttle()


def api_key():
    return (settings.flocki_geoapify_api_key or "").strip()


def _search(params, has_number):
    throttle.take()
    try:
        response = requests.get(SEARCH_URL, params={**params, "format": "json", "limit": 1, "apiKey": api_key()},
                                timeout=8)
    except requests.RequestException as exc:
        raise ProviderUnavailable(str(exc)) from exc
    if response.status_code in (401, 403):
        throttle.pause(3600)
        raise ProviderPaused(3600)
    if response.status_code == 429:
        throttle.pause(900)
        raise ProviderPaused(900)
    if response.status_code >= 400:
        raise ProviderUnavailable(f"Geoapify returned {response.status_code}")
    try:
        results = response.json().get("results") or []
    except ValueError as exc:
        raise ProviderUnavailable("Geoapify returned invalid JSON") from exc
    for hit in results[:1]:
        kind = hit.get("result_type")
        # A street match for a numbered address would put the pin somewhere along the road.
        if kind in EXACT_TYPES or (kind == "street" and not has_number):
            try:
                lat, lng = float(hit["lat"]), float(hit["lon"])
            except (KeyError, TypeError, ValueError):
                return None
            if -90 <= lat <= 90 and -180 <= lng <= 180:
                return round(lat, 8), round(lng, 8)
    return None


def _clean(value):
    return (value or "").strip()


def locate_address(address):
    street = _clean(address.street)
    if not street:
        return None
    params = {"street": street}
    for name, value in (("housenumber", address.street_number), ("postcode", address.postal_code),
                        ("city", address.city or address.suburb), ("state", address.province),
                        ("country", address.country)):
        if _clean(value):
            params[name] = _clean(value)
    return _search(params, bool(_clean(address.street_number)))


def locate_text(text):
    text = _clean(text)
    if not text:
        return None
    params = {"text": text}
    country = _clean(settings.flocki_address_country_code).lower()
    if country:
        params["bias"] = f"countrycode:{country}"
    return _search(params, any(char.isdigit() for char in text))


def _changed(state, key):
    history = state.attrs[key].history
    if not history.has_changes():
        return False
    if not history.deleted:
        return True
    return (history.added or [None])[0] != history.deleted[0]


def _reset(row):
    row.latitude = None
    row.longitude = None
    row.geocode_status = "pending"
    row.geocode_attempts = 0
    row.geocode_retry_at = None


def _mark_address(session, row, new):
    state = inspect(row)
    moved = new or any(_changed(state, key) for key in LOCATION_PARTS)
    located = new or _changed(state, "latitude") or _changed(state, "longitude")
    if located and row.latitude is not None and row.longitude is not None:
        if new or not _changed(state, "geocode_status"):
            row.geocode_status = "supplied"
        return
    if moved:
        _reset(row)
        session.info["geocode_wake"] = True


def _mark_venue(session, row, new):
    state = inspect(row)
    if row.address_source != "manual":
        if row.latitude is not None or row.geocode_status is not None:
            row.latitude = row.longitude = row.geocode_status = row.geocode_retry_at = None
            row.geocode_attempts = None
        return
    located = new or _changed(state, "latitude") or _changed(state, "longitude")
    if located and row.latitude is not None and row.longitude is not None:
        if new or not _changed(state, "geocode_status"):
            row.geocode_status = "supplied"
        return
    if new or _changed(state, "address") or _changed(state, "address_source"):
        _reset(row)
        session.info["geocode_wake"] = True


@event.listens_for(Session, "before_flush")
def _mark_changes(session, flush_context, instances):
    new = set(session.new)
    for row in list(session.new) + list(session.dirty):
        if isinstance(row, Address):
            _mark_address(session, row, row in new)
        elif isinstance(row, Venue):
            _mark_venue(session, row, row in new)


@event.listens_for(Session, "after_commit")
def _wake_after_commit(session):
    if session.info.pop("geocode_wake", False):
        wake()


@event.listens_for(Session, "after_rollback")
def _forget(session):
    session.info.pop("geocode_wake", None)


def addresses_in_use():
    """Addresses a map can show: homes, households, the church and event locations."""
    from src.app.church.models.database.models import Church
    from src.app.events.models.database.models import EventOccurrence, EventSeries

    return or_(
        Address.type == "home",
        Address.id.in_(select(Household.address_id)),
        Address.id.in_(select(Church.address_id).where(Church.address_id.is_not(None))),
        Address.id.in_(select(EventSeries.address_id).where(EventSeries.address_id.is_not(None))),
        Address.id.in_(select(EventOccurrence.address_id).where(EventOccurrence.address_id.is_not(None))),
    )


def _due(model, now):
    return (
        or_(model.latitude.is_(None), model.longitude.is_(None)),
        or_(model.geocode_status.is_(None), model.geocode_status == "pending"),
        or_(model.geocode_retry_at.is_(None), model.geocode_retry_at <= now),
    )


def _attempt(row, locate, now):
    try:
        point = locate(row)
    except ProviderUnavailable:
        row.geocode_attempts = (row.geocode_attempts or 0) + 1
        if row.geocode_attempts >= MAX_ATTEMPTS:
            row.geocode_status = "failed"
            row.geocode_retry_at = None
        else:
            row.geocode_status = "pending"
            row.geocode_retry_at = now + datetime.timedelta(hours=2 ** row.geocode_attempts)
        return
    row.geocode_retry_at = None
    if point is None:
        row.geocode_status = "unmatched"
        return
    row.latitude, row.longitude = point
    row.geocode_status = "found"


def run_batch(db, limit=BATCH_SIZE, now=None):
    """Look up a batch of due records. Returns how many were processed."""
    if not api_key():
        return 0
    now = now or _now()
    pending_first = case((Address.geocode_status == "pending", 0), else_=1)
    addresses = db.scalars(select(Address).where(*_due(Address, now), addresses_in_use())
                           .order_by(pending_first, Address.id).limit(limit)
                           .with_for_update(skip_locked=True)).all()
    venues = db.scalars(select(Venue).where(Venue.address_source == "manual", *_due(Venue, now))
                        .order_by(case((Venue.geocode_status == "pending", 0), else_=1), Venue.id)
                        .limit(max(limit - len(addresses), 0)).with_for_update(skip_locked=True)).all()
    processed = 0
    try:
        for row in addresses:
            _attempt(row, locate_address, now)
            processed += 1
        for row in venues:
            _attempt(row, lambda venue: locate_text(venue.address), now)
            processed += 1
    except ProviderPaused as exc:
        logger.warning("Geocoding paused: %s", exc)
    db.commit()
    return processed


_wake = threading.Event()
_stop = threading.Event()
_thread = None


def wake():
    _wake.set()


def _loop(session_factory):
    delay = FIRST_RUN_DELAY_SECONDS
    while not _stop.is_set():
        _wake.wait(delay)
        _wake.clear()
        delay = BACKFILL_INTERVAL_SECONDS
        if _stop.is_set():
            return
        try:
            from src.app.tenancy.context import tenant_context
            from src.app.tenancy.session import bind_request_session
            from src.app.tenancy.workers import list_active_tenants

            progressed = False
            for tenant in list_active_tenants():
                if _stop.is_set():
                    return
                if tenant.is_demo:
                    continue
                try:
                    with tenant_context(tenant):
                        while not _stop.is_set():
                            with session_factory() as db:
                                bind_request_session(db)
                                if not run_batch(db):
                                    break
                                progressed = True
                except Exception:
                    logger.exception("Geocoding batch failed for tenant %s", tenant.slug)
        except Exception:
            logger.exception("Geocoding batch failed")


def start_worker(session_factory):
    global _thread
    if not api_key() or not settings.flocki_geocode_worker or (_thread and _thread.is_alive()):
        return None
    _stop.clear()
    _thread = threading.Thread(target=_loop, args=(session_factory,), name="flocki-geocoder", daemon=True)
    _thread.start()
    return _thread


def stop_worker():
    _stop.set()
    _wake.set()
