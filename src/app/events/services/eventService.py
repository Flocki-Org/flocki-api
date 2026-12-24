import datetime

from fastapi import Depends
from sqlalchemy import select, update

from src.app.domain_events import registry as domain_events
from src.app.venues.models import Venue
from src.app.venues.service import (
    BUILTINS, CHURCH_VENUE_ID, ONLINE_VENUE_ID, allowed_for_group, church_venue, online_venue, venue_view,
)
from src.app.events import ministry_links, recurrence
from src.app.events.leader_defaults import apply_service_leader_defaults
from src.app.events.plan_layout import scheduled_minutes
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.database import models
from src.app.events.models.database.handover import ServiceHandover
from src.app.events.models.events import (
    CancelRange,
    ServiceLeaderPerson,
    CreateEvent,
    CreatedSeriesView,
    DuplicateEvent,
    EventTypeDetail,
    EventTypeInput,
    EventTypeUpdate,
    EventTypeView,
    LocationInput,
    LocationView,
    OccurrenceView,
    PlanInput,
    PlanItemInput,
    PlanItemView,
    ServiceItemAssignee,
    PlanView,
    RosterDutyView,
    RecurrenceInput,
    RecurrenceView,
    SeriesView,
    TemplateInput,
    UpdateEventSeries,
    UpdateOccurrence,
)
from src.app.groups.models.database.models import Group
from src.app.people.models.database.models import Address, Person
from src.app.people.models.people import ViewAddress
from src.app.rosters.models import DutyAssignment, RosterOmission
from src.app.rosters import lineups
from src.app.rosters.preaching import preacher_values, preaching_slot, single_sermon
from src.app.rosters.coverage_requests import roster_ministries, coverage_views, apply_roster_people
from src.app.rosters.service import (
    available, linked_people, personal_response, published_for_service, reading_item_kind, reading_match, rostered_worship_team, worship_plan_groups,
)
from src.app.departments.models.database.models import Department
from src.app.sermons.service import lock_occurrence, sync_plan_sermons

MAX_WINDOW_DAYS = 400


class NoEventTypeException(Exception):
    pass


class EventTypeInUseException(Exception):
    pass


class NoSeriesException(Exception):
    pass


class NoOccurrenceException(Exception):
    pass


class InvalidEventException(ValueError):
    pass


class NoOrderOfServiceException(Exception):
    pass


def occurrence_key(series_id, original_date):
    return f"{series_id}:{original_date.isoformat()}"


def parse_key(key):
    try:
        series_id, day = key.split(":", 1)
        return int(series_id), datetime.date.fromisoformat(day)
    except (ValueError, AttributeError):
        raise NoOccurrenceException("Occurrence key must look like '<series_id>:<YYYY-MM-DD>'")


def address_view(address):
    if address is None:
        return None
    return ViewAddress(
        id=address.id,
        type=address.type,
        building=address.building,
        unit=address.unit,
        street_number=address.street_number,
        street=address.street,
        suburb=address.suburb,
        city=address.city,
        province=address.province,
        country=address.country,
        postal_code=address.postal_code,
        latitude=address.latitude,
        longitude=address.longitude,
    )


def type_view(event_type):
    return EventTypeView(
        id=event_type.id,
        name=event_type.name,
        description=event_type.description,
        colour=event_type.colour,
        has_order_of_service=bool(event_type.has_order_of_service),
        tracks_attendance=bool(event_type.tracks_attendance),
        default_location=event_type.default_location or "address",
        display_order=event_type.display_order or 0,
        active=bool(event_type.active),
    )


def _person_name(person):
    if person is None:
        return None
    first = person.preferred_name or person.first_name or ""
    return " ".join(part for part in (first, person.last_name) if part) or None


class EventService:
    def __init__(self, dao: EventDAO = Depends(EventDAO)):
        self.dao = dao
        self._church_address_loaded = False
        self._church_address = None

    # Event types

    def type_details(self, rows):
        linked = ministry_links.ministries_for_types(self.dao.db, [row.id for row in rows])
        return [EventTypeDetail(
            **type_view(row).model_dump(),
            ministries=linked[row.id],
            ministry_ids=[ministry["id"] for ministry in linked[row.id]],
            default_ministry_keys=ministry_links.default_ministry_types(row.seed_key),
        ) for row in rows]

    def list_types(self, include_inactive=False):
        return self.type_details(self.dao.list_types(include_inactive))

    def _link_ministries(self, type_id, ministry_ids):
        if ministry_ids is None:
            return
        found = set(self.dao.db.scalars(select(Department.id).where(Department.id.in_(ministry_ids))))
        if found != set(ministry_ids):
            raise InvalidEventException("Choose existing ministries")
        ministry_links.replace_for_type(self.dao.db, type_id, found)

    def create_type(self, payload: EventTypeInput):
        if self.dao.get_type_by_name(payload.name):
            raise EventTypeInUseException("An event type with that name already exists")
        event_type = models.EventType(**payload.model_dump(exclude={"ministry_ids"}))
        self.dao.db.add(event_type)
        self.dao.db.flush()
        self._link_ministries(event_type.id, payload.ministry_ids)
        self.dao.db.commit()
        return self.type_details([event_type])[0]

    def update_type(self, type_id, payload: EventTypeUpdate):
        event_type = self._require_type(type_id, allow_inactive=True)
        data = payload.model_dump(exclude_unset=True)
        ministry_ids = data.pop("ministry_ids", None)
        if "name" in data:
            existing = self.dao.get_type_by_name(data["name"])
            if existing and existing.id != event_type.id:
                raise EventTypeInUseException("An event type with that name already exists")
        for key, value in data.items():
            setattr(event_type, key, value)
        self._link_ministries(event_type.id, ministry_ids)
        return self.type_details([self.dao.save_type(event_type)])[0]

    def delete_type(self, type_id):
        """Deactivate a type that events still use; delete it otherwise."""
        event_type = self._require_type(type_id, allow_inactive=True)
        if self.dao.type_in_use(type_id):
            event_type.active = False
            return self.type_details([self.dao.save_type(event_type)])[0]
        ministry_links.replace_for_type(self.dao.db, type_id, ())
        self.dao.delete_type(event_type)
        return None

    def _validate_venue(self, venue_id, group_id):
        if not allowed_for_group(self.dao.db, venue_id, group_id):
            raise InvalidEventException("Choose an approved venue for this group, or the church")

    def _set_venue(self, row, group_id, venue_id):
        self._validate_venue(venue_id, group_id)
        row.venue_builtin = BUILTINS.get(venue_id)
        row.venue_id = venue_id if venue_id is not None and venue_id > 0 else None

    @staticmethod
    def _is_rotating(series):
        return series.venue_mode == "rotating"

    def _configure_rotating_venue(self, series, venue_id, *, recurring):
        if series.group_id is None or not recurring:
            raise InvalidEventException("Rotating venues require a recurring group event")
        if venue_id is not None:
            raise InvalidEventException("Do not select a fixed venue for a rotating series")
        self._set_venue(series, series.group_id, None)
        self._apply_location(series, LocationInput())

    @staticmethod
    def _excluded(series, day):
        excluded = set()
        for rule in series.rotation_changes or []:
            if rule["effective_date"] > day.isoformat():
                break
            if rule["included"]:
                excluded.discard(rule["venue_id"])
            else:
                excluded.add(rule["venue_id"])
        return excluded

    def _initial_rotation(self, series, excluded):
        if not excluded:
            return
        if not self._is_rotating(series):
            raise InvalidEventException("Venue exclusions require rotating venues")
        series.group = self.dao.db.get(Group, series.group_id)
        day = max(series.start_date, datetime.date.today())
        self._edit_rotation(series, [
            {"venue_id": venue, "included": False, "effective_date": day}
            for venue in set(excluded)
        ])

    def _edit_rotation(self, series, rules):
        approved = {v.id for v in self._possible_venues(series)}
        if not rules or any(r["venue_id"] not in approved for r in rules):
            raise InvalidEventException("Select approved venues for a rotating series")
        timeline = {(r["effective_date"], r["venue_id"]): r for r in series.rotation_changes or []}
        for rule in rules:
            day = rule["effective_date"]
            if day < datetime.date.today():
                raise InvalidEventException("Choose today or a future date")
            rule["effective_date"] = day.isoformat()
            timeline[(day.isoformat(), rule["venue_id"])] = rule
        series.rotation_changes = [timeline[key] for key in sorted(timeline)]
        for rule in series.rotation_changes:
            day = datetime.date.fromisoformat(rule["effective_date"])
            if day >= datetime.date.today() and not approved - self._excluded(series, day):
                raise InvalidEventException("Keep at least one venue in the rotation")
        if series.id is None:
            return
        for row in self.dao.occurrences_for_series(series.id):
            day = row.moved_to_date or row.original_date
            if day >= datetime.date.today() and self._stored_venue(row) in self._excluded(series, day):
                self._set_venue(row, series.group_id, None)
                row.online_url = None

    def _possible_venues(self, series, day=None):
        if not self._is_rotating(series) or series.group is None:
            return []
        church, _ = self._display_venue(CHURCH_VENUE_ID, LocationView())
        result = [church]
        if series.group.allow_online_venue:
            result.append(online_venue())
        # Candidate addresses do not use the per-occurrence home-address grant.
        result.extend(venue_view(self.dao.db, venue) for venue in sorted(
            series.group.venues, key=lambda row: (row.name.casefold(), row.id),
        ))
        excluded = self._excluded(series, day) if day else set()
        return [v for v in result if v.id not in excluded]

    @staticmethod
    def _stored_venue(row):
        if row.venue_builtin == "church":
            return CHURCH_VENUE_ID
        if row.venue_builtin == "online":
            return ONLINE_VENUE_ID
        return row.venue_id

    def _display_venue(self, venue_id, location):
        # Old church locations still display the virtual Church option.
        if venue_id is None and location.use_church_address:
            venue_id = CHURCH_VENUE_ID
        if venue_id == CHURCH_VENUE_ID:
            if not hasattr(self, "_church_venue"):
                self._church_venue = church_venue(self.dao.db)
            return self._church_venue, LocationView(use_church_address=True, venue="Church",
                address=self._church_address_view(), online_url=location.online_url)
        if venue_id == ONLINE_VENUE_ID:
            return online_venue(), LocationView(venue="Online", online_url=location.online_url)
        if venue_id is not None:
            row = self.dao.db.get(Venue, venue_id)
            if row is not None:
                return venue_view(self.dao.db, row), LocationView(venue=row.name, online_url=location.online_url)
        return None, location

    # Series

    def create(self, payload: CreateEvent, actor_user_id=None):
        event_type = self._require_type(payload.event_type_id)
        self._require_group(payload.group_id)
        schedule = self._schedule(payload.start_date, payload.recurrence)
        location = payload.location or LocationInput(use_church_address=event_type.default_location == "church")
        series = models.EventSeries(
            event_type_id=event_type.id,
            attendance_mode=payload.attendance_mode or (
                ("group" if payload.group_id else "both") if event_type.tracks_attendance else "off"),
            group_id=payload.group_id,
            title=payload.title.strip(),
            description=payload.description,
            start_date=payload.start_date,
            start_time=None if payload.all_day else payload.start_time,
            end_time=None if payload.all_day else payload.end_time,
            all_day=payload.all_day,
            created_by_user_id=actor_user_id,
            venue_mode=payload.venue_mode,
        )
        self._apply_website(series, payload.model_dump())
        if self._is_rotating(series):
            self._configure_rotating_venue(series, payload.venue_id, recurring=schedule.is_recurring)
        else:
            self._require_address(location.address_id)
            self._apply_location(series, location)
            self._set_venue(series, payload.group_id, payload.venue_id)
        self._apply_schedule(series, schedule)
        self._initial_rotation(series, payload.excluded_venue_ids)
        self.dao.add_series(series)
        self.dao.save()
        saved = self.series_view(self.dao.get_series(series.id))
        return CreatedSeriesView(
            **saved.model_dump(),
            first_occurrence_date=recurrence.next_date(schedule, schedule.start_date),
        )

    def get_series(self, series_id):
        return self.series_view(self._require_series(series_id))

    def list_series(self, type_id=None, group_id=None, include_archived=False):
        return [self.series_view(row) for row in self.dao.list_series(type_id, group_id, include_archived)]

    def update_series(self, series_id, payload: UpdateEventSeries):
        """Change every occurrence of a series."""
        series = self._require_series(series_id)
        changes = payload.model_dump(exclude_unset=True)
        if "rotation_changes" in changes:
            if len(changes) != 1:
                raise InvalidEventException("Save rotation changes separately")
            self._edit_rotation(series, changes["rotation_changes"])
            self.dao.save()
            return self.series_view(self.dao.get_series(series.id))
        from src.app.notifications.service import schedule_snapshot, schedule_changes
        roster_before = (lineups.snapshot(self, series)
                         if set(changes) & {"date", "start_date", "start_time", "all_day", "recurrence"} else {})
        before = schedule_snapshot(self, series) if set(changes) & {"start_date", "start_time", "end_time", "all_day"} else {}
        if not series.frequency and "start_date" in changes:
            saved = self.dao.get_occurrence(series.id, series.start_date)
            if changes["start_date"] and changes["start_date"] != series.start_date:
                self._move_rostered_date(series.id, series.start_date, changes["start_date"])
                if saved is not None:
                    saved.original_date = changes["start_date"]
                    saved.moved_to_date = None
        self._apply_series_changes(series, changes)
        self.dao.flush()
        self._initial_rotation(series, changes.get("excluded_venue_ids"))
        self._clear_overrides(self.dao.occurrences_for_series(series.id), changes)
        self._drop_unscheduled(series)
        lineups.refresh_times(self, roster_before)
        if before:
            schedule_changes(self, series, before)
        self.dao.save()
        return self.series_view(self.dao.get_series(series.id))

    def archive_series(self, series_id):
        series = self._require_series(series_id)
        series.status = "archived"
        series.archived_at = datetime.datetime.now()
        return self.series_view(self.dao.save_series(series))

    def restore_series(self, series_id):
        series = self._require_series(series_id)
        series.status = "active"
        series.archived_at = None
        return self.series_view(self.dao.save_series(series))

    def set_series_image(self, series_id, image_id):
        series = self._require_series(series_id)
        series.image_id = image_id
        return self.series_view(self.dao.save_series(series))

    def duplicate_series(self, series_id, payload: DuplicateEvent, actor_user_id=None):
        """Copy a whole series, schedule included, so it starts on another date."""
        source = self._require_series(series_id)
        shift = payload.date - source.start_date
        copy = self._copy_series(source)
        copy.title = payload.title or source.title
        copy.start_date = payload.date
        copy.until = source.until + shift if source.until else None
        if payload.start_time is not None:
            copy.start_time = payload.start_time
        if payload.end_time is not None:
            copy.end_time = payload.end_time
        copy.created_by_user_id = actor_user_id
        self._validate_series(copy)
        created = self.dao.add_series(copy)
        self._copy_template(source.id, created.id)
        self.dao.save()
        return self.series_view(self.dao.get_series(created.id))

    # Occurrences

    def list_occurrences(self, start, end, type_ids=None, group_id=None, include_cancelled=True,
                         order_of_service_only=False):
        if end < start:
            raise InvalidEventException("End must be on or after start")
        if (end - start).days > MAX_WINDOW_DAYS:
            raise InvalidEventException(f"Ask for at most {MAX_WINDOW_DAYS} days at a time")
        series_rows = {
            row.id: row for row in self.dao.series_in_window(start, end, type_ids, group_id, order_of_service_only)
        }
        saved = {}
        for occurrence in self.dao.occurrences_in_window(start, end, type_ids, group_id, order_of_service_only):
            saved[(occurrence.series_id, occurrence.original_date)] = occurrence
            series_rows.setdefault(occurrence.series_id, occurrence.series)
        plan_counts = self.dao.plan_counts([row.id for row in saved.values()])
        template_counts = self.dao.template_counts(
            [row.id for row in series_rows.values() if row.event_type.has_order_of_service]
        )
        views = []
        for series in series_rows.values():
            schedule = recurrence.schedule_from_series(series)
            scheduled = set(recurrence.dates_between(schedule, start, end))
            for day in sorted(scheduled):
                occurrence = saved.pop((series.id, day), None)
                views.append(self._occurrence_view(series, day, occurrence, plan_counts, template_counts))
        for (series_id, day), occurrence in saved.items():
            series = series_rows[series_id]
            if not occurrence.attendance_version and occurrence.moved_to_date is None and not plan_counts.get(occurrence.id):
                continue
            views.append(self._occurrence_view(series, day, occurrence, plan_counts, template_counts))
        views = [view for view in views if start <= view.date <= end]
        if not include_cancelled:
            views = [view for view in views if view.status != "cancelled"]
        views.sort(key=lambda view: (view.date, view.all_day is False, view.start_time or datetime.time(), view.title))
        return views

    def get_occurrence(self, series_id, original_date):
        series = self._require_series(series_id)
        occurrence = self._existing_or_scheduled(series, original_date)
        return self._single_view(series, original_date, occurrence)

    def update_occurrence(self, series_id, original_date, payload: UpdateOccurrence):
        series = self._require_series(series_id)
        occurrence = self._existing_or_scheduled(series, original_date)
        changes = payload.model_dump(exclude_unset=True)
        scope = changes.pop("scope", "this")
        if "excluded_venue_ids" in changes and (scope == "this" or not series.frequency):
            raise InvalidEventException("Venue exclusions apply to a series")
        if not series.frequency:
            return self._update_once_off(series, changes)
        if scope == "this":
            return self._update_this(series, original_date, occurrence, changes)
        if "date" in changes:
            raise InvalidEventException("Moving a date only applies to 'this occurrence'")
        if scope == "all" or original_date <= series.start_date:
            self.update_series(series.id, UpdateEventSeries(**changes))
            refreshed = self.dao.get_series(series.id)
            return self._view_on_or_after(refreshed, original_date)
        return self._update_following(series, original_date, changes)

    def cancel_occurrence(self, series_id, original_date, reason=None):
        series = self._require_series(series_id)
        from src.app.notifications.service import schedule_notice
        occurrence = self._materialise(series, original_date, commit=False)
        was_cancelled = occurrence.status == "cancelled"
        occurrence.status = "cancelled"
        occurrence.cancel_reason = reason
        self.dao.flush()
        if not was_cancelled:
            self._cancel_leader(occurrence)
            schedule_notice(self.dao.db, occurrence, "cancelled")
        self.dao.save()
        return self._single_view(series, original_date, occurrence)

    def _cancel_leader(self, occurrence):
        from src.app.rosters.lineups import schedule_changed
        schedule_changed(self.dao.db, occurrence, cancelled=True)
        from src.app.rosters.leading import lookup, retire, set_leader
        db = self.dao.db
        for state in ("draft", "published"):
            slot = lookup(db, occurrence.series_id, occurrence.original_date, state)
            if slot:
                retire(db, slot)
                if state == "published":
                    set_leader(db, occurrence, None, None)

    def restore_occurrence(self, series_id, original_date):
        series = self._require_series(series_id)
        occurrence = self.dao.get_occurrence(series.id, original_date)
        if occurrence is None:
            raise NoOccurrenceException("That occurrence is not cancelled")
        from src.app.notifications.service import schedule_notice
        was_cancelled = occurrence.status == "cancelled"
        occurrence.status = "scheduled"
        occurrence.cancel_reason = None
        if was_cancelled:
            schedule_notice(self.dao.db, occurrence, "restored")
        self.dao.save()
        return self._single_view(series, original_date, occurrence)

    def cancel_range(self, series_id, payload: CancelRange):
        series = self._require_series(series_id)
        schedule = recurrence.schedule_from_series(series)
        days = recurrence.dates_between(schedule, payload.start, payload.end)
        from src.app.notifications.service import schedule_notice
        cancelled = []
        changed = []
        for day in days:
            occurrence = self._materialise(series, day, commit=False)
            if occurrence.status != "cancelled":
                changed.append(occurrence)
            occurrence.status = "cancelled"
            occurrence.cancel_reason = payload.reason
            cancelled.append((day, occurrence))
        self.dao.flush()
        for occurrence in changed:
            self._cancel_leader(occurrence)
            schedule_notice(self.dao.db, occurrence, "cancelled")
        self.dao.save()
        return [self._single_view(series, day, occurrence) for day, occurrence in cancelled]

    def set_occurrence_image(self, series_id, original_date, image_id):
        series = self._require_series(series_id)
        occurrence = self._materialise(series, original_date)
        occurrence.image_id = image_id
        self.dao.save()
        return self._single_view(series, original_date, occurrence)

    def duplicate_occurrence(self, series_id, original_date, payload: DuplicateEvent, actor_user_id=None):
        """Copy one date into a new once-off event, order of service included."""
        series = self._require_series(series_id)
        occurrence = self._existing_or_scheduled(series, original_date)
        view = self._single_view(series, original_date, occurrence)
        copy = self._copy_series(series)
        copy.title = payload.title or view.title
        copy.description = view.description
        copy.image_id = view.image_id
        copy.start_date = payload.date
        copy.start_time = payload.start_time if payload.start_time is not None else view.start_time
        copy.end_time = payload.end_time if payload.end_time is not None else view.end_time
        copy.frequency = None
        copy.venue_mode = "fixed"
        copy.interval = 1
        copy.by_weekday = None
        copy.by_set_pos = None
        copy.until = None
        copy.created_by_user_id = actor_user_id
        if occurrence is not None and occurrence.location_override and not self._is_rotating(series):
            copy.venue_id = None
            copy.venue_builtin = None
            copy.use_church_address = bool(occurrence.use_church_address)
            copy.address_id = occurrence.address_id
            copy.venue = occurrence.venue
            copy.online_url = occurrence.online_url
        if occurrence is not None and self._stored_venue(occurrence) is not None:
            copy.venue_id = occurrence.venue_id
            copy.venue_builtin = occurrence.venue_builtin
            if self._is_rotating(series) and copy.venue_builtin == "online":
                copy.online_url = occurrence.online_url
        created = self.dao.add_series(copy)
        destination = None
        if occurrence is not None and occurrence.plan_initialised:
            items = [self._clone_item(item) for item in self.dao.occurrence_items(occurrence.id)]
            self.dao.replace_template(created.id, items)
            if occurrence.worship_team_group_id is not None:
                destination = self._materialise(created, payload.date, commit=False)
                destination.worship_team_group_id = occurrence.worship_team_group_id
        else:
            self._copy_template(series.id, created.id)
        if occurrence is not None and series.event_type.has_order_of_service:
            # Keep a reference rather than carrying last Sunday's notes into this plan.
            destination = destination or self._materialise(created, payload.date, commit=False)
            self.dao.db.flush()
            self.dao.db.add(ServiceHandover(occurrence_id=destination.id, source_occurrence_id=occurrence.id))
        self.dao.save()
        return self.get_occurrence(created.id, payload.date)

    # Order of service

    def get_template(self, series_id):
        series = self._require_series(series_id)
        self._require_order_of_service(series)
        return [self._item_view(item) for item in self.dao.template_items(series.id)]

    def replace_template(self, series_id, payload: TemplateInput):
        series = self._require_series(series_id)
        self._require_order_of_service(series)
        self._check_plan_groups(payload.items, self.dao.template_items(series.id))
        self.dao.replace_template(series.id, [self._new_item(item) for item in payload.items])
        self.dao.save()
        return self.get_template(series.id)

    def _service_leader_person(self, person):
        return ServiceLeaderPerson(id=person.id, name=_person_name(person) or "Unnamed person") if person else None

    def get_plan(self, series_id, original_date):
        series = self._require_series(series_id)
        self._require_order_of_service(series)
        occurrence = self._existing_or_scheduled(series, original_date)
        self._persist_leader_defaults(occurrence)
        return self._plan_view(series, original_date, occurrence)

    def _persist_leader_defaults(self, occurrence):
        if (
            occurrence is None
            or not occurrence.plan_initialised
            or not occurrence.service_leader_id
            or occurrence.status == "cancelled"
        ):
            return
        items = self.dao.occurrence_items(occurrence.id)
        if apply_service_leader_defaults(items, occurrence.service_leader_id):
            self.dao.save()

    def fill_published_reader(self, series_id, original_date):
        """Persist a safe singleton match when publishing a roster, without rewriting the plan."""
        occurrence = self.dao.get_occurrence(series_id, original_date)
        if occurrence is None:
            return
        occurrence = lock_occurrence(self.dao.db, occurrence)
        if not occurrence.plan_initialised or occurrence.status == "cancelled":
            return
        items = self.dao.occurrence_items(occurrence.id)
        matched = reading_match(items, published_for_service(self.dao.db, series_id, original_date))
        if not matched:
            return
        series = self._require_series(series_id)
        if series.archived_at:
            return
        final = occurrence.plan_status == "final"
        if final:
            from src.app.notifications.service import final_digest, final_notice
            previous = occurrence.notification_final_digest or final_digest(
                self._plan_view(series, original_date, occurrence, fill_reader=False)
            )
        item, slot = matched
        item.person_id, item.roster_assignment_id = slot.person_id, slot.id
        self.dao.db.flush()
        if final:
            final_notice(self.dao.db, occurrence, previous, self._plan_view(series, original_date, occurrence))

    def save_plan(self, series_id, original_date, payload: PlanInput, actor=None, *, authorize=False):
        series = self._require_series(series_id)
        self._require_order_of_service(series)
        occurrence = self._materialise(series, original_date, commit=False)
        self.dao.db.flush()
        occurrence = lock_occurrence(self.dao.db, occurrence)
        previous_digest = occurrence.notification_final_digest
        if occurrence.plan_status == "final" and previous_digest is None:
            from src.app.notifications.service import final_digest
            previous_digest = final_digest(self._plan_view(series, original_date, occurrence, fill_reader=False))
            occurrence.notification_final_digest = previous_digest
        full_editor = False
        if authorize:
            from src.app.events.permissions import allows_plan, authorize_plan_write

            current = self._plan_view(series, original_date, occurrence)
            payload = authorize_plan_write(self.dao.db, actor, current, payload)
            full_editor = allows_plan(self.dao.db, actor, current, "services.edit")
        ministry, worship_groups = worship_plan_groups(self.dao.db)
        duties = published_for_service(self.dao.db, series.id, original_date)
        view = self._single_view(series, original_date, occurrence)
        managed = {m.ministry_key for m in roster_ministries(self.dao.db, view)}
        rostered_team = rostered_worship_team(ministry, worship_groups, duties) if occurrence.status != "cancelled" else None
        if "worship" in managed:
            # Never interpret a plan edit as a roster change, including older clients.
            occurrence.worship_team_group_id = rostered_team.id if rostered_team else None
            for item in payload.items:
                if item.item_type == "song":
                    item.assigned_group_id = None
                    item.skip_worship_team_default = False
        elif "worship_team_group_id" in payload.model_fields_set and occurrence.worship_team_group_id != payload.worship_team_group_id:
            if payload.worship_team_group_id and (
                payload.worship_team_group_id not in worship_groups
                or not worship_groups[payload.worship_team_group_id].rosterable
            ):
                raise InvalidEventException("Choose an active group from the Worship ministry")
            occurrence.worship_team_group_id = payload.worship_team_group_id
        team_id = occurrence.worship_team_group_id
        if occurrence.status != "cancelled":
            apply_roster_people(self.dao.db, payload.items, duties, managed)
        active = {slot.id: slot for slot in duties if slot.plan_item_kind == "reading" and available(slot)}
        used = set()
        # A stale link can be kept unchanged, but cannot be newly chosen.
        previous_rows = self.dao.occurrence_items(occurrence.id)
        previous_links = {
            (item.roster_assignment_id, item.person_id)
            for item in previous_rows
            if reading_item_kind(item) == "corporate_reading" and item.roster_assignment_id and item.person_id
        }
        for item in payload.items:
            # An already-open older web client omits this field for the new item type.
            # Preserve the link only when it uniquely matches the same saved reading.
            if item.item_type == "corporate_reading" and "roster_assignment_id" not in item.model_fields_set and item.person_id:
                matching = [row for row in previous_rows if row.roster_assignment_id
                            and reading_item_kind(row) == "corporate_reading" and row.person_id == item.person_id
                            and (row.scripture_reference or "") == (item.scripture_reference or "")
                            and (row.title or "") == (item.title or "")]
                candidates = [candidate for candidate in payload.items if candidate.item_type == "corporate_reading"
                              and candidate.person_id == item.person_id and (candidate.title or "") == (item.title or "")
                              and (candidate.scripture_reference or "") == (item.scripture_reference or "")]
                if len(matching) == len(candidates) == 1:
                    item.roster_assignment_id = matching[0].roster_assignment_id
            if not item.roster_assignment_id:
                continue
            slot = active.get(item.roster_assignment_id)
            if (not slot or reading_item_kind(item) != "corporate_reading" or item.person_id != slot.person_id
                    or item.assigned_group_id or item.roster_assignment_id in used):
                if (reading_item_kind(item) == "corporate_reading" and not item.assigned_group_id
                        and item.roster_assignment_id not in used
                        and (item.roster_assignment_id, item.person_id) in previous_links):
                    used.add(item.roster_assignment_id)
                    continue
                raise InvalidEventException("A roster assignment changed. Reload the plan and check the reader before saving.")
            used.add(slot.id)
        if occurrence.status != "cancelled" and (full_editor or not authorize):
            matched = reading_match(payload.items, duties)
            if matched:
                item, slot = matched
                item.person_id, item.roster_assignment_id = slot.person_id, slot.id
            sermon = single_sermon(payload.items)
            if sermon and not (sermon.person_id or (sermon.person_name or "").strip() or sermon.assigned_group_id):
                slot = preaching_slot(self.dao.db, series.id, original_date)
                if slot:
                    sermon.person_id = slot.person_id
        if occurrence.status != "cancelled":
            apply_service_leader_defaults(payload.items, occurrence.service_leader_id)
        self._check_plan_groups(payload.items, previous_rows)
        new_items = [self._new_item(item) for item in payload.items]
        sync_plan_sermons(self.dao.db, occurrence, payload.items, new_items, actor, full_editor=full_editor)
        for incoming, item in zip(payload.items, new_items):
            response = incoming.assignment_response
            assignee = self._item_assignee(item, team_id)
            if response and assignee and response.assignee == assignee:
                item.assignment_response = models.ServiceItemAssignmentResponse(response={
                    **response.model_dump(),
                    "note": (response.note or "").strip() or None,
                })
        self.dao.replace_occurrence_items(occurrence.id, new_items)
        if "service_theme" in payload.model_fields_set:
            occurrence.service_theme = (payload.service_theme or "").strip() or None
        if payload.status == "draft":
            occurrence.leader_review = False
            occurrence.final_leader_id = None
        occurrence.plan_status = payload.status
        occurrence.plan_initialised = True
        if payload.status == "final":
            from src.app.notifications.service import final_notice
            self.dao.db.flush()
            final_notice(self.dao.db, occurrence, previous_digest, self._plan_view(series, original_date, occurrence))
            if previous_digest is None:
                # Finalisation is a church-wide event. The selected team is only a
                # destination for the existing worship Slack path in final_notice.
                domain_events.publish(self.dao.db, "service_plan.finalized", entity_id=occurrence.id,
                                      actor_id=actor.id if actor else None, scope_id=None)
        self.dao.save()
        return self._plan_view(series, original_date, occurrence)

    def reset_plan(self, series_id, original_date, *, actor=None, authorize=False):
        series = self._require_series(series_id)
        self._require_order_of_service(series)
        occurrence = self.dao.get_occurrence(series.id, original_date)
        if occurrence is not None:
            occurrence = lock_occurrence(self.dao.db, occurrence)
            if authorize and occurrence.plan_status == "final":
                from src.app.events.permissions import require_plan

                require_plan(self.dao.db, actor, self._plan_view(series, original_date, occurrence), "services.finalise")
            self.dao.replace_occurrence_items(occurrence.id, [])
            occurrence.plan_initialised = False
            occurrence.plan_status = "draft"
            self.dao.save()
        return self._plan_view(series, original_date, occurrence)

    # Views

    def series_view(self, series):
        schedule = recurrence.schedule_from_series(series)
        recurrence_view = None
        if schedule.is_recurring:
            recurrence_view = RecurrenceView(
                frequency=schedule.frequency,
                interval=schedule.interval,
                weekdays=list(schedule.weekdays),
                positions=list(schedule.positions),
                until=schedule.until,
                label=recurrence.describe(schedule),
            )
        venue, location = self._display_venue(self._stored_venue(series), self._series_location(series))
        return SeriesView(
            id=series.id,
            title=series.title,
            description=series.description,
            event_type=type_view(series.event_type),
            group_id=series.group_id,
            group_name=series.group.name if series.group else None,
            image_id=series.image_id,
            location=location,
            venue=venue,
            venue_id=venue.id if venue is not None else None,
            venue_mode=series.venue_mode or "fixed",
            possible_venues=self._possible_venues(series),
            rotation_changes=series.rotation_changes or [],
            start_date=series.start_date,
            start_time=series.start_time,
            end_time=series.end_time,
            all_day=bool(series.all_day),
            attendance_mode=series.attendance_mode or "off",
            website_public=bool(series.website_public),
            website_immediate=bool(series.website_immediate),
            website_details=series.website_details,
            recurrence=recurrence_view,
            schedule_label=recurrence.describe(schedule),
            next_date=recurrence.next_date(schedule, datetime.date.today()),
            status=series.status,
        )

    def _single_view(self, series, original_date, occurrence):
        plan_counts = self.dao.plan_counts([occurrence.id]) if occurrence is not None and occurrence.id else {}
        template_counts = self.dao.template_counts([series.id]) if series.event_type.has_order_of_service else {}
        return self._occurrence_view(series, original_date, occurrence, plan_counts, template_counts)

    def _occurrence_view(self, series, original_date, occurrence, plan_counts, template_counts):
        overridden = []
        title = series.title
        description = series.description
        image_id = series.image_id
        day = original_date
        start_time = series.start_time
        end_time = series.end_time
        rotating = self._is_rotating(series)
        location = LocationView() if rotating else self._series_location(series)
        venue_id = None if rotating else self._stored_venue(series)
        explicit_venue = False
        status = "scheduled"
        cancel_reason = None
        if occurrence is not None:
            if occurrence.title:
                title = occurrence.title
                overridden.append("title")
            if occurrence.description:
                description = occurrence.description
                overridden.append("description")
            if occurrence.image_id:
                image_id = occurrence.image_id
                overridden.append("image")
            if occurrence.moved_to_date:
                day = occurrence.moved_to_date
                overridden.append("date")
            if occurrence.start_time:
                start_time = occurrence.start_time
                overridden.append("start_time")
            if occurrence.end_time:
                end_time = occurrence.end_time
                overridden.append("end_time")
            if occurrence.location_override and not rotating:
                location = LocationView(
                    use_church_address=bool(occurrence.use_church_address),
                    address=self._church_address_view() if occurrence.use_church_address else address_view(occurrence.address),
                    venue=occurrence.venue,
                    online_url=occurrence.online_url,
                )
                # Older per-date locations remain authoritative for that date.
                if occurrence.use_church_address or occurrence.address_id or occurrence.venue:
                    venue_id = None
                overridden.append("location")
            saved_venue = self._stored_venue(occurrence)
            if saved_venue is not None:
                explicit_venue = True
                venue_id = saved_venue
                if rotating and saved_venue == ONLINE_VENUE_ID:
                    location = LocationView(online_url=occurrence.online_url)
                overridden.append("venue_id")
            status = occurrence.status
            cancel_reason = occurrence.cancel_reason
        venue, location = self._display_venue(venue_id, location)
        plan_state = None
        plan_item_count = 0
        if series.event_type.has_order_of_service:
            if occurrence is not None and occurrence.plan_initialised:
                plan_state = occurrence.plan_status or "draft"
                plan_item_count = plan_counts.get(occurrence.id, 0)
            else:
                plan_state = "not_started"
                plan_item_count = template_counts.get(series.id, 0)
        return OccurrenceView(
            key=occurrence_key(series.id, original_date),
            id=occurrence.id if occurrence is not None else None,
            series_id=series.id,
            original_date=original_date,
            date=day,
            start_time=None if series.all_day else start_time,
            end_time=None if series.all_day else end_time,
            all_day=bool(series.all_day),
            attendance_mode=(occurrence and occurrence.attendance_mode) or series.attendance_mode or "off",
            website_public=bool(series.website_public),
            website_immediate=bool(series.website_immediate),
            website_details=series.website_details,
            title=title,
            description=description,
            event_type=type_view(series.event_type),
            group_id=series.group_id,
            group_name=series.group.name if series.group else None,
            image_id=image_id,
            location=location,
            venue=venue,
            venue_id=venue.id if venue is not None else None,
            venue_mode=series.venue_mode or "fixed",
            possible_venues=self._possible_venues(series, day),
            venue_override=explicit_venue,
            is_recurring=bool(series.frequency),
            schedule_label=recurrence.describe(recurrence.schedule_from_series(series)),
            status=status,
            cancel_reason=cancel_reason,
            overridden_fields=overridden,
            plan_state=plan_state,
            plan_item_count=plan_item_count,
        )

    def _plan_view(self, series, original_date, occurrence, *, fill_reader=True):
        if occurrence is not None and occurrence.plan_initialised:
            items = self.dao.occurrence_items(occurrence.id)
            status = occurrence.plan_status or "draft"
            initialised = True
        else:
            items = self.dao.template_items(series.id)
            status = "draft"
            initialised = False
        view = self._single_view(series, original_date, occurrence)
        item_views = []
        cursor = None
        if view.start_time is not None:
            cursor = datetime.datetime.combine(view.date, view.start_time)
        saved_team = self.dao.db.get(Group, occurrence.worship_team_group_id) if occurrence and occurrence.worship_team_group_id else None
        duties = published_for_service(self.dao.db, series.id, original_date) if view.status != "cancelled" else []
        ministry, worship_groups = worship_plan_groups(self.dao.db)
        rostered_team = rostered_worship_team(ministry, worship_groups, duties)
        ministries = roster_ministries(self.dao.db, view)
        managed = {m.ministry_key for m in ministries}
        team = rostered_team if "worship" in managed else saved_team or (rostered_team if status == "draft" else None)
        total = 0
        starts_by_key = {}
        for item in items:
            item_view = self._item_view(item, worship_team=team)
            if "worship" in managed and item_view.item_type == "song":
                item_view.assigned_group_id = None
                item_view.assigned_group_name = None
                item_view.skip_worship_team_default = False
                item_view.effective_group_id = team.id if team else None
                item_view.effective_group_name = team.name if team else None
                if item_view.assignment_response and item_view.assignment_response.assignee.group_id != (team.id if team else None):
                    item_view.assignment_response = None
            if cursor is not None:
                if item.timing_key:
                    starts_by_key[item.timing_key] = cursor.time()
                item_view.planned_start = starts_by_key.get(item.during_item_key, cursor.time())
            minutes = scheduled_minutes(item)
            total += minutes
            if cursor is not None:
                cursor += datetime.timedelta(minutes=minutes)
            item_views.append(item_view)
        leader = self.dao.db.get(Person, occurrence.service_leader_id) if occurrence and occurrence.service_leader_id else None
        if leader and view.status != "cancelled":
            apply_service_leader_defaults(item_views, leader.id, person_name=_person_name(leader))
        from src.app.rosters import leading
        ministry = leading.ministry(self.dao.db)
        slot = next((d for d in duties if d.purpose == leading.PURPOSE), None)
        answer = personal_response(slot) if slot else None
        review = bool(occurrence and occurrence.leader_review)
        previous = self.dao.db.get(Person, occurrence.final_leader_id) if review and occurrence.final_leader_id else None
        if slot and slot.response == "withdrawn":
            answer = "unavailable"
        if ministry and leader and not leading.eligible(self.dao.db, ministry.id, leader.id):
            answer = "unavailable"
        if fill_reader:
            matched = reading_match(item_views, duties)
            if matched:
                item, reader = matched
                item.person_id, item.roster_assignment_id = reader.person_id, reader.id
                item.person_display_name = _person_name(self.dao.db.get(Person, reader.person_id))
        if fill_reader and view.status != "cancelled":
            apply_roster_people(self.dao.db, item_views, duties, managed)
        sermon = single_sermon(item_views)
        several_sermons = sermon is None and any(item.item_type == "sermon" for item in item_views)
        preacher = (preacher_values(self.dao.db, preaching_slot(self.dao.db, series.id, original_date))
                    if not several_sermons and view.status != "cancelled" and duties else None)
        linked = linked_people(self.dao.db, (d.person_id for d in duties))
        roster_views = [RosterDutyView(
            id=slot.id, label=slot.label, note=slot.note, ministry=self.dao.db.get(Department, slot.department_id).name,
            person_id=slot.person_id,
            person_name=(_person_name(self.dao.db.get(Person, slot.person_id)) or "Reader") if slot.person_id
                else self.dao.db.get(Group, slot.group_id).name,
            plan_item_kind=slot.plan_item_kind,
            response=personal_response(slot), response_expected=slot.person_id in linked if slot.person_id else None,
        ) for slot in duties if slot.purpose != leading.PURPOSE]
        return PlanView(occurrence=view, initialised=initialised, service_leader=self._service_leader_person(leader),
                        leading_ministry_id=ministry.id if ministry else None,
                        leading_roster=bool(ministry and ministry.roster_enabled),
                        leader_response_expected=slot.person_id in linked if slot else None,
                        leader_reply=answer, leader_review=review, final_leader_name=_person_name(previous) if previous else None,
                        leader_slot_id=slot.id if slot else None, leader_revision=slot.revision if slot else None,
                        roster_coverage=coverage_views(self.dao.db, view, occurrence.id if occurrence else None, ministries),
                        roster_duties=roster_views, rostered_preacher=preacher,
                        service_theme=occurrence.service_theme if occurrence else None,
                        worship_team_group_id=team.id if team else None,
                        worship_team_group_name=team.name if team else None,
                        effective_worship_team_group_id=team.id if team else None,
                        effective_worship_team_group_name=team.name if team else None,
                        worship_team_options=[{"id": group.id, "name": group.name} for group in worship_groups.values() if group.rosterable and "worship" not in managed],
                        rostered_worship_team={"id": rostered_team.id, "name": rostered_team.name} if rostered_team else None,
                        status=status, total_minutes=total, items=item_views)

    @staticmethod
    def _item_assignee(item, worship_team_group_id=None):
        person_id = item.person_id
        person_name = (item.person_name or "").strip() if not person_id else None
        group_id = item.assigned_group_id
        if group_id is None and item.item_type == "song" and not item.skip_worship_team_default:
            group_id = worship_team_group_id
        if person_id or person_name or group_id:
            return ServiceItemAssignee(person_id=person_id, person_name=person_name or None, group_id=group_id)
        return None

    def _item_view(self, item, worship_team=None):
        group = item.assigned_group
        if group is None and item.item_type == "song" and not item.skip_worship_team_default:
            group = worship_team
        song = item.song
        sermon = item.sermon
        assignee = self._item_assignee(item, worship_team.id if worship_team else None)
        if sermon:
            # A preacher can also be reassigned in Sermons, outside this plan.
            assignee = ServiceItemAssignee(
                person_id=sermon.preacher_id,
                person_name=None if sermon.preacher_id else ((sermon.preacher_name or "").strip() or None),
                group_id=group.id if group else None,
            )
        recorded = item.assignment_response if item.occurrence_id and assignee else None
        response = recorded.response if recorded else None
        if response and response.get("assignee") != assignee.model_dump():
            response = None
        return PlanItemView(
            id=item.id,
            position=item.position,
            item_type=reading_item_kind(item),
            title=sermon.title if sermon else item.title,
            sermon_id=sermon.id if sermon else None,
            sermon_revision=sermon.revision if sermon else None,
            sermon_series_name=sermon.series.name if sermon and sermon.series else None,
            sermon_youtube_url=sermon.youtube_url if sermon else None,
            song_id=item.song_id,
            song_key=item.song_key,
            scripture_reference=sermon.passage if sermon else item.scripture_reference,
            assigned_group_id=item.assigned_group_id,
            assigned_group_name=item.assigned_group.name if item.assigned_group else None,
            skip_worship_team_default=bool(item.skip_worship_team_default),
            skip_leader_default=bool(item.skip_leader_default),
            effective_group_id=group.id if group else None,
            effective_group_name=group.name if group else None,
            person_id=sermon.preacher_id if sermon else item.person_id,
            person_name=sermon.preacher_name if sermon else item.person_name,
            duration_minutes=item.duration_minutes,
            notes=sermon.service_notes if sermon else item.notes,
            leader_cue=item.leader_cue,
            section_id=item.section_id,
            section_title=item.section_title,
            timing_key=item.timing_key,
            during_item_key=item.during_item_key,
            assignment_response=response,
            roster_assignment_id=item.roster_assignment_id,
            song_name=song.name if song else None,
            song_ccli_number=song.ccli_number if song else None,
            song_default_key=song.song_key if song else None,
            person_display_name=(_person_name(sermon.preacher) or sermon.preacher_name) if sermon else (_person_name(item.person) or item.person_name),
        )

    # Internals

    def _move_rostered_date(self, series_id, source, target):
        self.dao.db.execute(update(RosterOmission).where(
            RosterOmission.series == series_id, RosterOmission.day == source
        ).values(day=target))
        self.dao.db.execute(update(DutyAssignment).where(
            DutyAssignment.service_series_id == series_id,
            DutyAssignment.service_original_date == source,
        ).values(service_original_date=target, revision=DutyAssignment.revision + 1))

    def _update_once_off(self, series, changes):
        if "date" in changes:
            changes["start_date"] = changes.pop("date")
        from src.app.notifications.service import schedule_snapshot, schedule_changes
        previous_start = series.start_date
        roster_before = (lineups.snapshot(self, series)
                         if set(changes) & {"date", "start_date", "start_time", "all_day", "recurrence"} else {})
        before = schedule_snapshot(self, series) if set(changes) & {"start_date", "start_time", "end_time", "all_day"} else {}
        self._apply_series_changes(series, changes)
        if series.start_date != previous_start and not series.frequency:
            self._move_rostered_date(series.id, previous_start, series.start_date)
            saved = self.dao.get_occurrence(series.id, previous_start)
            if saved is not None:
                saved.original_date = series.start_date
                saved.moved_to_date = None
        self.dao.flush()
        self._clear_overrides(self.dao.occurrences_for_series(series.id), {"venue_id": changes["venue_id"]} if "venue_id" in changes else {})
        self._drop_unscheduled(series)
        lineups.refresh_times(self, roster_before)
        if before:
            schedule_changes(self, series, before)
        self.dao.save()
        refreshed = self.dao.get_series(series.id)
        return self._view_on_or_after(refreshed, refreshed.start_date)

    def _update_this(self, series, original_date, occurrence, changes):
        for blocked in ("event_type_id", "group_id", "recurrence", "all_day", "venue_mode",
                        "website_public", "website_immediate", "website_details"):
            if blocked in changes:
                raise InvalidEventException(f"'{blocked}' applies to the whole series, not one occurrence")
        from src.app.notifications.service import schedule_key, schedule_notice
        occurrence = occurrence or self._materialise(series, original_date, commit=False)
        if changes.get("attendance_mode") and not occurrence.attendance_data:
            occurrence.attendance_mode = changes["attendance_mode"]
        roster_before = (lineups.snapshot(self, series, original_date, only=True)
                         if set(changes) & {"date", "start_date", "start_time", "all_day", "recurrence"} else {})
        prior = self._single_view(series, original_date, occurrence)
        before = schedule_key(prior)
        if "title" in changes:
            occurrence.title = (changes["title"] or "").strip() or None
        if "description" in changes:
            occurrence.description = changes["description"] or None
        if "date" in changes:
            new_date = changes["date"]
            occurrence.moved_to_date = None if new_date in (None, original_date) else new_date
        if "start_time" in changes:
            occurrence.start_time = changes["start_time"]
        if "end_time" in changes:
            occurrence.end_time = changes["end_time"]
        start = occurrence.start_time or series.start_time
        end = occurrence.end_time or series.end_time
        if start and end and end <= start:
            raise InvalidEventException("End time must be after the start time")
        if "venue_id" in changes:
            self._set_venue(occurrence, series.group_id, changes["venue_id"])
        if self._is_rotating(series):
            day = occurrence.moved_to_date or original_date
            if self._stored_venue(occurrence) in self._excluded(series, day):
                raise InvalidEventException("This venue is outside the rotation on that date")
            # Rotating dates can have only an approved venue, not a legacy free-form location.
            if "venue_id" in changes or "location" in changes:
                venue_id = self._stored_venue(occurrence)
                location = changes.get("location")
                occurrence.location_override = False
                occurrence.use_church_address = None
                occurrence.address_id = None
                occurrence.venue = None
                if venue_id != ONLINE_VENUE_ID:
                    occurrence.online_url = None
                elif "location" in changes:
                    occurrence.online_url = location.get("online_url") if location else None
        elif "location" in changes:
            location = changes["location"]
            if location is None:
                occurrence.location_override = False
                occurrence.use_church_address = None
                occurrence.address_id = None
                occurrence.venue = None
                occurrence.online_url = None
            else:
                self._require_address(location.get("address_id"))
                occurrence.location_override = True
                occurrence.use_church_address = bool(location.get("use_church_address"))
                occurrence.address_id = location.get("address_id")
                occurrence.venue = location.get("venue")
                occurrence.online_url = location.get("online_url")
        if "venue_id" in changes and changes["venue_id"] is None:
            occurrence.use_church_address = None
            occurrence.address_id = None
            occurrence.venue = None
            if occurrence.online_url is None:
                occurrence.location_override = False
        self.dao.flush()
        updated = self._single_view(series, original_date, occurrence)
        if (updated.date, updated.start_time) != (prior.date, prior.start_time):
            lineups.refresh_times(self, roster_before)
        if schedule_key(updated) != before:
            schedule_notice(self.dao.db, occurrence, "rescheduled")
        self.dao.save()
        return self._single_view(series, original_date, self.dao.get_occurrence(series.id, original_date))

    def _update_following(self, series, original_date, changes):
        from src.app.notifications.service import schedule_snapshot, schedule_changes
        roster_before = (lineups.snapshot(self, series, original_date)
                         if set(changes) & {"date", "start_date", "start_time", "all_day", "recurrence"} else {})
        before = schedule_snapshot(self, series, original_date) if set(changes) & {"start_time", "end_time", "all_day"} else {}
        copy = self._copy_series(series)
        # A split continues the series. Ordinary duplicates stay private.
        copy.website_public = series.website_public
        copy.website_immediate = series.website_immediate
        copy.website_details = series.website_details
        copy.start_date = original_date
        series.until = original_date - datetime.timedelta(days=1)
        self._apply_series_changes(copy, changes, keep_start=True)
        moving = self.dao.occurrences_for_series(series.id, from_date=original_date)
        if "group_id" in changes and ("venue_id" not in changes or self._is_rotating(copy)):
            for occurrence in moving:
                self._validate_venue(self._stored_venue(occurrence), copy.group_id)
        self.dao.db.add(copy)
        self.dao.flush()
        created = copy
        self._copy_template(series.id, created.id)
        db = self.dao.db
        db.execute(update(RosterOmission).where(
            RosterOmission.series == series.id, RosterOmission.day >= original_date
        ).values(series=created.id))
        for occurrence in moving:
            occurrence.series_id = created.id
        self.dao.db.execute(update(DutyAssignment).where(
            DutyAssignment.service_series_id == series.id,
            DutyAssignment.service_original_date >= original_date,
        ).values(service_series_id=created.id, revision=DutyAssignment.revision + 1))
        self.dao.flush()
        self._initial_rotation(created, changes.get("excluded_venue_ids"))
        self._clear_overrides(self.dao.occurrences_for_series(created.id), changes)
        self._drop_unscheduled(created)
        lineups.refresh_times(self, roster_before)
        if before:
            schedule_changes(self, created, before)
        self.dao.save()
        refreshed = self.dao.get_series(created.id)
        return self._view_on_or_after(refreshed, original_date)

    def _view_on_or_after(self, series, day):
        schedule = recurrence.schedule_from_series(series)
        target = day if recurrence.occurs_on(schedule, day) else recurrence.next_date(schedule, day)
        if target is None:
            target = series.start_date
        occurrence = self.dao.get_occurrence(series.id, target)
        return self._single_view(series, target, occurrence)

    @staticmethod
    def _apply_website(series, changes):
        public = bool(series.website_public) if changes.get("website_public") is None else changes["website_public"]
        if changes.get("website_immediate") and not public:
            raise InvalidEventException("Only public events can be displayed immediately")
        series.website_public = public
        if not public:
            series.website_immediate = False
        elif changes.get("website_immediate") is not None:
            series.website_immediate = changes["website_immediate"]
        if "website_details" in changes:
            series.website_details = changes["website_details"]

    def _apply_series_changes(self, series, changes, keep_start=False):
        if changes.get("attendance_mode"):
            series.attendance_mode = changes["attendance_mode"]
        if changes.get("venue_mode") is not None:
            series.venue_mode = changes["venue_mode"]
        rotating = self._is_rotating(series)
        if not rotating or changes.get("group_id", series.group_id) != series.group_id:
            series.rotation_changes = None
        self._apply_website(series, changes)
        if "event_type_id" in changes:
            series.event_type_id = self._require_type(changes["event_type_id"]).id
        if "group_id" in changes:
            self._require_group(changes["group_id"])
            new_group = changes["group_id"]
            if "venue_id" not in changes and not rotating:
                self._validate_venue(self._stored_venue(series), new_group)
            if "venue_id" not in changes or rotating:
                for occurrence in self.dao.occurrences_for_series(series.id) if series.id is not None else ():
                    self._validate_venue(self._stored_venue(occurrence), new_group)
            series.group_id = new_group
        if "venue_id" in changes and not rotating:
            self._set_venue(series, series.group_id, changes["venue_id"])
        if "title" in changes:
            title = (changes["title"] or "").strip()
            if not title:
                raise InvalidEventException("An event needs a title")
            series.title = title
        if "description" in changes:
            series.description = changes["description"]
        if "all_day" in changes and changes["all_day"] is not None:
            series.all_day = changes["all_day"]
        if "start_time" in changes:
            series.start_time = changes["start_time"]
        if "end_time" in changes:
            series.end_time = changes["end_time"]
        if series.all_day:
            series.start_time = None
            series.end_time = None
        if series.start_time and series.end_time and series.end_time <= series.start_time:
            raise InvalidEventException("End time must be after the start time")
        if not rotating and "location" in changes and changes["location"] is not None:
            location = LocationInput(**changes["location"])
            self._require_address(location.address_id)
            self._apply_location(series, location)
        if "start_date" in changes and changes["start_date"] is not None and not keep_start:
            series.start_date = changes["start_date"]
        if "recurrence" in changes:
            raw = changes["recurrence"]
            schedule = self._schedule(series.start_date, RecurrenceInput(**raw) if raw else None)
            self._apply_schedule(series, schedule)
        else:
            self._validate_series(series)
        if rotating:
            self._configure_rotating_venue(series, changes.get("venue_id"), recurring=bool(series.frequency))
            # The series has no shared venue; editing it must not erase confirmed dates.
            changes.pop("venue_id", None)
            changes.pop("location", None)

    def _clear_overrides(self, occurrences, changes):
        for occurrence in occurrences:
            if "title" in changes:
                occurrence.title = None
            if "description" in changes:
                occurrence.description = None
            if "start_time" in changes:
                occurrence.start_time = None
            if "end_time" in changes:
                occurrence.end_time = None
            if "venue_id" in changes:
                occurrence.venue_id = None
                occurrence.venue_builtin = None
                occurrence.use_church_address = None
                occurrence.address_id = None
                occurrence.venue = None
                if occurrence.online_url is None:
                    occurrence.location_override = False
            if "location" in changes:
                occurrence.location_override = False
                occurrence.use_church_address = None
                occurrence.address_id = None
                occurrence.venue = None
                occurrence.online_url = None

    def _drop_unscheduled(self, series):
        """Remove saved dates the schedule no longer produces, unless they hold an order of service."""
        schedule = recurrence.schedule_from_series(series)
        occurrences = self.dao.occurrences_for_series(series.id)
        if not occurrences:
            return
        counts = self.dao.plan_counts([row.id for row in occurrences])
        for occurrence in occurrences:
            if recurrence.occurs_on(schedule, occurrence.original_date):
                continue
            if occurrence.attendance_version or counts.get(occurrence.id) or occurrence.moved_to_date:
                continue
            self.dao.delete_occurrence(occurrence)

    def _existing_or_scheduled(self, series, original_date):
        occurrence = self.dao.get_occurrence(series.id, original_date)
        if occurrence is not None:
            return occurrence
        if not recurrence.occurs_on(recurrence.schedule_from_series(series), original_date):
            raise NoOccurrenceException(f"'{series.title}' does not happen on {original_date.isoformat()}")
        return None

    def _materialise(self, series, original_date, commit=True):
        occurrence = self._existing_or_scheduled(series, original_date)
        if occurrence is not None:
            return occurrence
        occurrence = models.EventOccurrence(series_id=series.id, original_date=original_date, status="scheduled")
        if commit:
            return self.dao.add_occurrence(occurrence)
        self.dao.db.add(occurrence)
        return occurrence

    def _schedule(self, start_date, rule: RecurrenceInput | None):
        raw = recurrence.Schedule(
            start_date=start_date,
            frequency=rule.frequency if rule else None,
            interval=rule.interval if rule else 1,
            weekdays=tuple(rule.weekdays) if rule else (),
            positions=tuple(rule.positions) if rule else (),
            until=rule.until if rule else None,
        )
        try:
            return recurrence.validate(raw)
        except recurrence.InvalidRecurrence as exc:
            raise InvalidEventException(str(exc))

    def _apply_schedule(self, series, schedule):
        series.start_date = schedule.start_date
        series.frequency = schedule.frequency
        series.interval = schedule.interval
        series.by_weekday = ",".join(schedule.weekdays) or None
        series.by_set_pos = ",".join(str(value) for value in schedule.positions) or None
        series.until = schedule.until

    def _validate_series(self, series):
        self._apply_schedule(series, self._schedule_from_columns(series))

    def _schedule_from_columns(self, series):
        current = recurrence.schedule_from_series(series)
        try:
            return recurrence.validate(current)
        except recurrence.InvalidRecurrence as exc:
            raise InvalidEventException(str(exc))

    def _apply_location(self, series, location: LocationInput):
        series.use_church_address = location.use_church_address
        series.address_id = None if location.use_church_address else location.address_id
        series.venue = location.venue
        series.online_url = location.online_url

    def _series_location(self, series):
        return LocationView(
            use_church_address=bool(series.use_church_address),
            address=self._church_address_view() if series.use_church_address else address_view(series.address),
            venue=series.venue,
            online_url=series.online_url,
        )

    def _church_address_view(self):
        if not self._church_address_loaded:
            self._church_address = address_view(self.dao.church_address())
            self._church_address_loaded = True
        return self._church_address

    def _copy_series(self, source):
        return models.EventSeries(
            event_type_id=source.event_type_id,
            attendance_mode=source.attendance_mode,
            group_id=source.group_id,
            title=source.title,
            description=source.description,
            image_id=source.image_id,
            use_church_address=source.use_church_address,
            address_id=source.address_id,
            venue=source.venue,
            venue_id=source.venue_id,
            venue_builtin=source.venue_builtin,
            rotation_changes=source.rotation_changes,
            venue_mode=source.venue_mode or "fixed",
            online_url=source.online_url,
            start_date=source.start_date,
            start_time=source.start_time,
            end_time=source.end_time,
            all_day=source.all_day,
            frequency=source.frequency,
            interval=source.interval,
            by_weekday=source.by_weekday,
            by_set_pos=source.by_set_pos,
            until=source.until,
            status="active",
            created_by_user_id=source.created_by_user_id,
        )

    def _copy_template(self, source_series_id, target_series_id):
        items = [self._clone_item(item) for item in self.dao.template_items(source_series_id)]
        if items:
            self.dao.replace_template(target_series_id, items)

    def _clone_item(self, item):
        return models.ServicePlanItem(
            item_type=reading_item_kind(item),
            title=item.title,
            song_id=item.song_id,
            song_key=item.song_key,
            scripture_reference=item.scripture_reference,
            person_id=item.person_id,
            person_name=item.person_name,
            assigned_group_id=item.assigned_group_id,
            skip_worship_team_default=item.skip_worship_team_default,
            skip_leader_default=item.skip_leader_default,
            duration_minutes=item.duration_minutes,
            notes=item.notes,
            leader_cue=item.leader_cue,
            section_id=item.section_id,
            section_title=item.section_title,
            timing_key=item.timing_key,
            during_item_key=item.during_item_key,
        )

    def _check_plan_groups(self, items, previous):
        # Keep saved assignments editable when a group is later disabled.
        from collections import Counter
        def keys(rows):
            return Counter((i.assigned_group_id, i.item_type, i.song_id, i.title)
                           for i in rows if i.assigned_group_id)
        for group_id, *_ in keys(items) - keys(previous):
            group = self.dao.db.get(Group, group_id)
            if group and not group.rosterable:
                raise InvalidEventException("Choose a group enabled for rostering")

    def _new_item(self, item: PlanItemInput):
        if item.song_id is not None and not self.dao.song_exists(item.song_id):
            raise InvalidEventException(f"No song with ID {item.song_id}")
        if item.person_id is not None and self.dao.db.get(Person, item.person_id) is None:
            raise InvalidEventException(f"No person with ID {item.person_id}")
        self._require_group(item.assigned_group_id)
        return models.ServicePlanItem(**item.model_dump(exclude={"sermon_id", "sermon_revision", "assignment_response"}))

    def _require_type(self, type_id, allow_inactive=False):
        event_type = self.dao.get_type(type_id)
        if event_type is None or (not allow_inactive and not event_type.active):
            raise NoEventTypeException("Event type does not exist")
        return event_type

    def _require_series(self, series_id):
        series = self.dao.get_series(series_id)
        if series is None:
            raise NoSeriesException("Event does not exist")
        return series

    def _require_group(self, group_id):
        if group_id is None:
            return
        if self.dao.db.get(Group, group_id) is None:
            raise InvalidEventException(f"No group with ID {group_id}")

    def _require_address(self, address_id):
        if address_id is None:
            return
        if self.dao.db.get(Address, address_id) is None:
            raise InvalidEventException(f"No address with ID {address_id}")

    def _require_order_of_service(self, series):
        if not series.event_type.has_order_of_service:
            raise NoOrderOfServiceException(f"'{series.event_type.name}' events do not have an order of service")
