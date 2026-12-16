from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import joinedload, selectinload

from src.app.config import settings
from src.app.events.models.database.models import (
    EventOccurrence,
    EventSeries,
    ServicePlanItem,
)
from src.app.events.permissions import has_global
from src.app.events.recurrence import (
    dates_between,
    occurs_on,
    schedule_from_series,
    validate,
)
from src.app.sermons.models import Sermon
from src.app.sermons.service import display_name

from .models import Publication, Website, WebsiteImage


def live_document(db):
    return db.scalar(
        select(Publication.content).join(Website, Website.live == Publication.id).where(Website.id == 1)
    )


def website_url(db, origin=None):
    """Shared URL resolver for invitations, email and notifications."""
    doc = live_document(db)
    if not doc:
        return None
    if doc["mode"] == "external":
        return doc["external"]
    base = (origin or settings.flocki_public_origin).rstrip("/")
    return base + "/web" if base else None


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
        "pages": pages,
        "listings": [
            e for e in doc["listings"] if ("visit" if e["kind"] == "services" else "events") in active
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
        added = {i["source"] for i in draft[key]} - {i["source"] for i in previous.get(key, [])}
        if added and not has_global(db, actor, permission):
            raise HTTPException(403, "You need access to the source library")
        query = select(model.id).where(model.id.in_(added))
        if model is Sermon:
            query = query.where(Sermon.share_ready == 1)
        if added and added - set(db.scalars(query)):
            raise HTTPException(422, "A selected record no longer exists")


def calendar(db, listings, now=None):
    """Use live dates and overrides, but never internal titles, descriptions or venues."""
    if not listings:
        return []
    now = now or datetime.now(ZoneInfo(settings.flocki_website_timezone))
    today = now.date()
    end = today + timedelta(days=180)
    chosen = {item["source"]: item for item in listings}
    query = (
        select(EventSeries)
        .options(
            selectinload(
                EventSeries.occurrences.and_(
                    EventOccurrence.original_date.between(today, end)
                    | EventOccurrence.moved_to_date.between(today, end)
                )
            ).load_only(
                EventOccurrence.original_date,
                EventOccurrence.moved_to_date,
                EventOccurrence.start_time,
                EventOccurrence.end_time,
                EventOccurrence.status,
            )
        )
        .where(EventSeries.id.in_(chosen), EventSeries.archived_at.is_(None), EventSeries.status == "active")
    )
    results = []
    for series in db.scalars(query):
        listing = chosen[series.id]
        schedule = validate(schedule_from_series(series))
        overrides = {o.original_date: o for o in series.occurrences}
        dates = set(dates_between(schedule, today, end))
        dates.update(
            d
            for d, o in overrides.items()
            if o.moved_to_date and today <= o.moved_to_date <= end and occurs_on(schedule, d)
        )
        for day in dates:
            override = overrides.get(day)
            if override and override.status == "cancelled":
                continue
            actual = (override and override.moved_to_date) or day
            start = (override and override.start_time) or series.start_time
            finish = (override and override.end_time) or series.end_time or start
            if not today <= actual <= end or (
                actual == today and finish and finish < now.time() and not series.all_day
            ):
                continue
            results.append(
                dict(
                    **listing,
                    day=actual.isoformat(),
                    time=start.strftime("%H:%M") if start and not series.all_day else "",
                )
            )
    return sorted(results, key=lambda e: (e["day"], e["time"], e.get("title", "")))


def public_data(db, doc):
    # Public text is an approved snapshot. Removing a sermon removes its listing too.
    site = visible(doc)
    ids = [m["source"] for m in site["messages"]]
    existing = (
        set(db.scalars(select(Sermon.id).where(Sermon.id.in_(ids), Sermon.share_ready == 1)))
        if ids
        else set()
    )
    messages = [m for m in site.pop("messages") if m["source"] in existing]
    entries = calendar(db, site.pop("listings"))

    def clean(item):
        return {k: v for k, v in item.items() if k != "source"}

    return {
        "site": site,
        "sermons": [clean(m) for m in sorted(messages, key=lambda m: m["day"] or "", reverse=True)],
        "events": [clean(e) for e in entries if e["kind"] == "events"][:30],
        "services": [clean(e) for e in entries if e["kind"] == "services"][:12],
    }
