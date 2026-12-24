from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from dateutil.relativedelta import relativedelta
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from src.app.config import settings
from src.app.events.models.database.models import (
    EventOccurrence,
    EventSeries,
    EventType,
    ServicePlanItem,
)
from src.app.events.permissions import has_global
from src.app.events.recurrence import (
    dates_between,
    describe,
    next_date,
    occurs_on,
    schedule_from_series,
    validate,
)
from src.app.sermons.models import Sermon
from src.app.sermons.service import display_name

from .models import Publication, Website, WebsiteImage


def live_document(db):
    return db.scalar(
        select(Publication.content).join(Website, Website.live == Publication.id).order_by(Website.id).limit(1)
    )


def website_url(db, origin=None):
    """Shared URL resolver for invitations, email and notifications."""
    doc = live_document(db)
    if not doc:
        return None
    if doc["mode"] == "external":
        return doc["external"]
    from src.app.tenancy.links import tenant_link_origin

    base = (origin or tenant_link_origin() or settings.flocki_public_origin).rstrip("/")
    return base + "/web" if base else None


def editor_document(doc):
    # Old snapshots may still contain manually selected events.
    return {
        **doc,
        "event_window_months": doc.get("event_window_months", 1),
        "listings": [e for e in doc["listings"] if e["kind"] == "services"],
    }


def visible(doc):
    pages = [p for p in doc["pages"] if p["enabled"]]
    active = {p["slug"] for p in pages}
    fields = (
        "name",
        "description",
        "theme",
        "primary",
        "accent",
        "font",
        "logo",
        "address",
        "email",
        "phone",
        "social",
    )
    result = {
        **{key: doc[key] for key in fields},
        "lockup": doc.get("lockup", False),
        "layout": doc.get("layout"),
        "hero_style": doc.get("hero_style"),
        "pages": pages,
        "listings": [
            e for e in doc["listings"] if e["kind"] == "services" and "visit" in active
        ],
        "messages": doc["messages"] if "sermons" in active else [],
    }
    if "contact" not in active:
        result.update(email="", phone="", social=[])
    if not active.intersection({"visit", "contact"}):
        result["address"] = ""
    return result


def image_ids(doc):
    return {doc["logo"], *(p["image"] for p in doc["pages"]), *(e["image"] for e in doc["listings"])} - {None}


def sources(db, actor):
    events, sermons = [], []
    if has_global(db, actor, "events.view"):
        events = [
            {"source": e.id, "title": e.title, "start": e.start_date, "recurring": bool(e.frequency)}
            for e in db.scalars(
                select(EventSeries)
                .where(EventSeries.archived_at.is_(None), EventSeries.status == "active")
                .where(EventSeries.event_type.has(EventType.has_order_of_service.is_(True)))
                .order_by(EventSeries.start_date.desc())
            )
        ]
    if has_global(db, actor, "sermons.view"):
        query = (
            select(Sermon, EventOccurrence)
            .outerjoin(ServicePlanItem, ServicePlanItem.sermon_id == Sermon.id)
            .outerjoin(EventOccurrence, ServicePlanItem.occurrence_id == EventOccurrence.id)
            .where(Sermon.share_ready == 1)
            .options(joinedload(Sermon.preacher), joinedload(Sermon.series))
            .order_by(Sermon.id.desc())
        )
        for s, occurrence in db.execute(query):
            day = (occurrence.moved_to_date or occurrence.original_date) if occurrence else None
            sermons.append(
                {
                    "source": s.id,
                    "title": s.title or s.passage or "Sermon",
                    "speaker": display_name(s.preacher, s.preacher_name) or "",
                    "series": s.series.name if s.series else "",
                    "passage": s.passage or "",
                    "summary": (s.summary or "")[:10000],
                    "video": s.youtube_url or None,
                    "day": day,
                }
            )
    return {"events": events, "sermons": sermons}


def validate_references(db, actor, draft, previous):
    ids = image_ids(draft)
    if ids - set(db.scalars(select(WebsiteImage.id).where(WebsiteImage.id.in_(ids)))):
        raise HTTPException(422, "Choose images from the website library")
    for key, model, permission in (
        ("listings", EventSeries, "events.view"),
        ("messages", Sermon, "sermons.view"),
    ):
        existing = [i for i in previous.get(key, []) if i.get("kind") != "events"]
        added = {i["source"] for i in draft[key]} - {i["source"] for i in existing}
        if added and not has_global(db, actor, permission):
            raise HTTPException(403, "You need access to the source library")
        query = select(model.id).where(model.id.in_(added))
        if model is Sermon:
            query = query.where(Sermon.share_ready == 1)
        else:
            query = query.where(EventSeries.event_type.has(EventType.has_order_of_service.is_(True)))
        if added and added - set(db.scalars(query)):
            raise HTTPException(422, "A selected record no longer exists")


def _upcoming(series, now, end, *, nearest):
    schedule = validate(schedule_from_series(series))
    today = now.date()
    overrides = {o.original_date: o for o in series.occurrences}

    def candidate(day, override):
        if override and override.status == "cancelled":
            return None
        start = (override and override.start_time) or series.start_time
        finish = (override and override.end_time) or series.end_time or start
        if day == today and finish and finish <= now.time() and not series.all_day:
            return None
        return day.isoformat(), start.strftime("%H:%M") if start and not series.all_day else ""

    # A move can bring a date in from outside the window, even from the past.
    dates = []
    for original, override in overrides.items():
        moved = override.moved_to_date
        if moved and moved >= today and (end is None or moved <= end) and occurs_on(schedule, original):
            if value := candidate(moved, override):
                dates.append(value)

    # Immediate events have no upper bound. Stop at the first valid unmoved
    # occurrence and compare it with the moved dates above.
    def scheduled():
        if not nearest:
            yield from dates_between(schedule, today, end)
            return
        cursor = today
        while (day := next_date(schedule, cursor)) and (end is None or day <= end):
            yield day
            if day == date.max:
                break
            cursor = day + timedelta(days=1)

    for day in scheduled():
        override = overrides.get(day)
        if override and override.moved_to_date:
            continue
        if value := candidate(day, override):
            dates.append(value)
            if nearest:
                break
    return [min(dates)] if nearest and dates else dates


def _active_series(db, today, condition):
    overrides = (EventOccurrence.original_date >= today) | (EventOccurrence.moved_to_date >= today)
    query = (
        select(EventSeries)
        .where(EventSeries.archived_at.is_(None), EventSeries.status == "active", condition)
        .options(
            selectinload(EventSeries.occurrences.and_(overrides)).load_only(
                EventOccurrence.original_date,
                EventOccurrence.moved_to_date,
                EventOccurrence.start_time,
                EventOccurrence.end_time,
                EventOccurrence.status,
            )
        )
        .execution_options(populate_existing=True)
    )
    return db.scalars(query)


def _chronological(item):
    return item["day"], item["time"], item.get("title", "")


def calendar(db, listings, now=None):
    """Visit-page services retain the published text and schedule."""
    if not listings:
        return []
    now = now or datetime.now(ZoneInfo(settings.flocki_website_timezone))
    end = now.date() + timedelta(days=180)
    chosen = {item["source"]: item for item in listings}
    results = []
    for series in _active_series(db, now.date(), EventSeries.id.in_(chosen)):
        for day, time in _upcoming(series, now, end, nearest=False):
            results.append(dict(**chosen[series.id], day=day, time=time))
    return sorted(results, key=_chronological)


def regular_services(db, source_ids, now=None):
    """Normal recurring hours for known service selections, not occurrence overrides."""
    if not source_ids:
        return []
    now = now or datetime.now(ZoneInfo(settings.flocki_website_timezone))
    condition = (
        EventSeries.id.in_(source_ids)
        & EventSeries.frequency.is_not(None)
        & EventSeries.event_type.has(EventType.has_order_of_service.is_(True))
    )
    result = []
    for series in _active_series(db, now.date(), condition):
        if not _upcoming(series, now, None, nearest=True):
            continue
        schedule = validate(schedule_from_series(series))
        result.append({
            "source": series.id,
            "day_label": describe(schedule),
            "start_time": series.start_time.strftime("%H:%M") if series.start_time and not series.all_day else None,
            "end_time": series.end_time.strftime("%H:%M") if series.end_time and not series.all_day else None,
        })
    return sorted(result, key=lambda item: item["source"])


def public_events(db, months, now=None, *, preview=False):
    """Only explicitly public series are eligible, including in preview."""
    now = now or datetime.now(ZoneInfo(settings.flocki_website_timezone))
    today = now.date()
    end = today + relativedelta(months=months)
    if preview:
        # The editor can switch windows locally using the church's calendar boundaries.
        windows = [(today + relativedelta(months=i)).isoformat() for i in range(1, months + 1)]
    results = []
    for series in _active_series(db, today, EventSeries.website_public.is_(True)):
        limit = None if series.website_immediate else end
        for day, time in _upcoming(series, now, limit, nearest=True):
            item = dict(
                kind="events", title=series.title, details=series.website_details or "",
                day=day, time=time, image=None, link=None,
            )
            if preview:
                item["minimum_months"] = 0 if series.website_immediate else next(
                    i for i, boundary in enumerate(windows, 1) if day <= boundary
                )
            results.append(item)
    return sorted(results, key=_chronological)


def public_data(db, doc):
    # Sermon text is an approved snapshot. Removing a sermon removes its listing too.
    site = visible(doc)
    ids = [m["source"] for m in site["messages"]]
    existing = (
        set(db.scalars(select(Sermon.id).where(Sermon.id.in_(ids), Sermon.share_ready == 1)))
        if ids
        else set()
    )
    messages = [m for m in site.pop("messages") if m["source"] in existing]
    listings = site.pop("listings")
    entries = calendar(db, listings)
    hours = {item["source"]: item for item in regular_services(db, [item["source"] for item in listings])}
    events = []
    if any(page["slug"] == "events" for page in site["pages"]):
        events = public_events(db, doc.get("event_window_months", 1))

    def clean(item):
        return {k: v for k, v in item.items() if k != "source"}

    return {
        "site": site,
        "sermons": [clean(m) for m in sorted(messages, key=lambda m: m["day"] or "", reverse=True)],
        "events": events,
        "services": [clean(e) for e in entries[:12]],
        "regular_services": [
            {
                **clean(hours[item["source"]]),
                "title": item["title"],
                "details": item["details"],
                "link": item["link"],
            }
            for item in listings if item["source"] in hours
        ],
    }
