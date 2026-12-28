import datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from src.app.church.models.database.models import Church
from src.app.dashboard.services.dashboardService import (
    WIDGET_IDS,
    DashboardLayoutInput,
    DashboardService,
    WidgetSetting,
)
from src.app.database import Base
from src.app.events import recurrence
from src.app.events.daos.eventDAO import EventDAO
from src.app.events.models.database import models as event_models
from src.app.events.models.events import (
    CancelRange,
    CreateEvent,
    DuplicateEvent,
    EventTypeInput,
    LocationInput,
    PlanInput,
    PlanItemInput,
    RecurrenceInput,
    TemplateInput,
    UpdateOccurrence,
)
from src.app.events.services.eventService import (
    EventService,
    InvalidEventException,
    NoOccurrenceException,
    NoOrderOfServiceException,
)
from src.app.events.services.songUsageService import SongUsageService
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.model_registry import import_all_models
from src.app.people.models.database.models import Address, Person
from src.app.seed import EVENT_TYPES, ReferenceSeed
from src.app.users.models.database.models import User
from src.app.users.models.login import TokenData
from src.app.worship.models.database.models import Song

D = datetime.date
T = datetime.time


@pytest.fixture()
def db():
    import_all_models()
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    session = sessionmaker(bind=engine)()
    ReferenceSeed(session).seed()
    yield session
    session.close()


@pytest.fixture()
def events(db):
    return EventService(EventDAO(db))


def _type(db, name):
    return db.query(event_models.EventType).filter(event_models.EventType.name == name).one()


def _sunday_service(events, db, **extra):
    payload = dict(
        event_type_id=_type(db, "Sunday Service").id,
        title="Morning Service",
        start_date=D(2026, 11, 1),
        start_time=T(9, 0),
        end_time=T(10, 30),
        recurrence=RecurrenceInput(frequency="weekly", weekdays=["SU"]),
    )
    payload.update(extra)
    return events.create(CreateEvent(**payload))


def worship_groups(db, *names):
    from src.app.departments.models.database.models import Department
    ministry = Department(name="Renamed worship ministry", ministry_key="worship")
    db.add(ministry)
    db.flush()
    groups = [Group(name=name, department_id=ministry.id, status="active") for name in names]
    db.add_all(groups)
    db.flush()
    return groups


def _dates(views):
    return [view.date for view in views]


# Recurrence

def test_recurrence_patterns():
    first_and_third_monday = recurrence.validate(recurrence.Schedule(
        start_date=D(2026, 11, 1), frequency="monthly", weekdays=("MO",), positions=(1, 3),
    ))
    assert recurrence.dates_between(first_and_third_monday, D(2026, 11, 1), D(2026, 12, 31)) == [
        D(2026, 11, 2), D(2026, 11, 16), D(2026, 12, 7), D(2026, 12, 21),
    ]
    assert recurrence.describe(first_and_third_monday) == "1st and 3rd Monday of every month"

    last_friday = recurrence.validate(recurrence.Schedule(
        start_date=D(2026, 11, 1), frequency="monthly", weekdays=("FR",), positions=(-1,),
    ))
    assert recurrence.dates_between(last_friday, D(2026, 11, 1), D(2026, 12, 31)) == [D(2026, 11, 27), D(2026, 12, 25)]

    fortnightly = recurrence.validate(recurrence.Schedule(start_date=D(2026, 11, 3), frequency="weekly", interval=2))
    assert fortnightly.weekdays == ("TU",)
    assert recurrence.dates_between(fortnightly, D(2026, 11, 1), D(2026, 11, 30)) == [D(2026, 11, 3), D(2026, 11, 17)]
    assert recurrence.describe(fortnightly) == "Every 2 weeks on Tuesday"

    yearly = recurrence.validate(recurrence.Schedule(
        start_date=D(2026, 12, 25), frequency="yearly", until=D(2028, 1, 1),
    ))
    assert recurrence.dates_between(yearly, D(2026, 1, 1), D(2030, 1, 1)) == [D(2026, 12, 25), D(2027, 12, 25)]

    with pytest.raises(recurrence.InvalidRecurrence):
        recurrence.validate(recurrence.Schedule(start_date=D(2026, 11, 1), frequency="monthly", weekdays=("MO",)))


def test_seeded_event_types_and_flags(db, events):
    types = {view.name: view for view in events.list_types()}
    assert list(types) == [name for name, *_ in EVENT_TYPES]
    assert types["Sunday Service"].has_order_of_service and types["Sunday Service"].tracks_attendance
    assert types["Bible Study"].tracks_attendance and not types["Bible Study"].has_order_of_service
    assert not types["Social / Community"].tracks_attendance
    ReferenceSeed(db).seed()
    assert len(events.list_types()) == len(EVENT_TYPES)


def test_type_delete_deactivates_when_in_use(db, events):
    created = events.create_type(EventTypeInput(name="Book club"))
    assert events.delete_type(created.id) is None
    _sunday_service(events, db)
    in_use = events.delete_type(_type(db, "Sunday Service").id)
    assert in_use.active is False


# Calendar and occurrences

def test_weekly_series_lists_occurrences_with_church_location(db, events):
    church_address = Address(street="1 Church Street", city="Cape Town")
    db.add(church_address)
    db.flush()
    db.add(Church(created=datetime.datetime.now(), address_id=church_address.id))
    db.commit()

    series = _sunday_service(events, db)
    assert series.schedule_label == "Weekly on Sunday"
    assert series.location.use_church_address
    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 30))
    assert _dates(views) == [D(2026, 11, 1), D(2026, 11, 8), D(2026, 11, 15), D(2026, 11, 22), D(2026, 11, 29)]
    assert views[0].location.address.street == "1 Church Street"
    assert views[0].plan_state == "not_started"
    assert views[0].id is None


@pytest.mark.parametrize("missing_weekday", [None, ""])
def test_calendar_defaults_stored_weekly_series_to_start_weekday(db, events, missing_weekday):
    # Demo seeding/imports can bypass the normal create-series validation.
    series = event_models.EventSeries(
        title="Imported weekly service", event_type_id=_type(db, "Sunday Service").id,
        start_date=D(2026, 11, 1), frequency="weekly", interval=2,
        by_weekday=missing_weekday,
    )
    db.add(series)
    db.commit()

    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 30))
    assert _dates(views) == [D(2026, 11, 1), D(2026, 11, 15), D(2026, 11, 29)]
    assert {view.schedule_label for view in views} == {"Every 2 weeks on Sunday"}
    # Reading a legacy series does not rewrite it.
    assert series.by_weekday == missing_weekday


def test_bible_study_defaults_to_address_and_once_off(db, events):
    address = Address(street="12 Oak Lane", city="Durbanville")
    db.add(address)
    db.commit()
    study = events.create(CreateEvent(
        event_type_id=_type(db, "Bible Study").id,
        title="Tuesday study",
        start_date=D(2026, 11, 3),
        start_time=T(19, 0),
        location=LocationInput(address_id=address.id, online_url="https://meet.example/study"),
        recurrence=RecurrenceInput(frequency="weekly", weekdays=["TU"]),
    ))
    assert study.location.address.street == "12 Oak Lane"
    once = events.create(CreateEvent(event_type_id=_type(db, "Social / Community").id, title="Braai", start_date=D(2026, 11, 7)))
    assert once.schedule_label == "Once-off"
    assert not once.location.use_church_address
    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 9))
    assert [(view.title, view.date) for view in views] == [("Tuesday study", D(2026, 11, 3)), ("Braai", D(2026, 11, 7))]
    with pytest.raises(NoOccurrenceException):
        events.get_occurrence(study.id, D(2026, 11, 4))


def test_this_occurrence_override_and_move(db, events):
    series = _sunday_service(events, db)
    moved = events.update_occurrence(series.id, D(2026, 11, 15), UpdateOccurrence(
        title="Baptism Sunday", start_time=T(10, 0), end_time=T(12, 0), date=D(2026, 11, 14),
    ))
    assert moved.title == "Baptism Sunday"
    assert moved.date == D(2026, 11, 14)
    assert set(moved.overridden_fields) == {"title", "date", "start_time", "end_time"}
    views = events.list_occurrences(D(2026, 11, 8), D(2026, 11, 22))
    assert [(view.date, view.title) for view in views] == [
        (D(2026, 11, 8), "Morning Service"),
        (D(2026, 11, 14), "Baptism Sunday"),
        (D(2026, 11, 22), "Morning Service"),
    ]
    with pytest.raises(InvalidEventException):
        events.update_occurrence(series.id, D(2026, 11, 22), UpdateOccurrence(
            recurrence=RecurrenceInput(frequency="weekly", weekdays=["SA"]),
        ))


def test_all_scope_changes_series_and_clears_matching_overrides(db, events):
    series = _sunday_service(events, db)
    events.update_occurrence(series.id, D(2026, 11, 15), UpdateOccurrence(title="Special", start_time=T(10, 0)))
    events.update_occurrence(series.id, D(2026, 11, 22), UpdateOccurrence(scope="all", start_time=T(9, 30)))
    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 30))
    assert {view.start_time for view in views} == {T(9, 30)}
    assert [view.title for view in views if view.date == D(2026, 11, 15)] == ["Special"]


def test_following_scope_splits_series(db, events):
    series = _sunday_service(events, db)
    events.update_occurrence(series.id, D(2026, 11, 22), UpdateOccurrence(title="Rename later"))
    result = events.update_occurrence(series.id, D(2026, 11, 15), UpdateOccurrence(
        scope="following", title="Morning Worship", start_time=T(9, 30),
    ))
    assert result.series_id != series.id
    assert result.date == D(2026, 11, 15)
    old = events.get_series(series.id)
    assert old.recurrence.until == D(2026, 11, 14)
    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 29))
    assert [(view.date, view.title, view.start_time) for view in views] == [
        (D(2026, 11, 1), "Morning Service", T(9, 0)),
        (D(2026, 11, 8), "Morning Service", T(9, 0)),
        (D(2026, 11, 15), "Morning Worship", T(9, 30)),
        (D(2026, 11, 22), "Morning Worship", T(9, 30)),
        (D(2026, 11, 29), "Morning Worship", T(9, 30)),
    ]


def test_pattern_change_drops_unscheduled_saved_dates_but_keeps_plans(db, events):
    series = _sunday_service(events, db)
    events.cancel_occurrence(series.id, D(2026, 11, 8), "Camp")
    events.save_plan(series.id, D(2026, 11, 15), PlanInput(items=[PlanItemInput(item_type="prayer", duration_minutes=5)]))
    events.update_occurrence(series.id, D(2026, 11, 1), UpdateOccurrence(
        scope="all", recurrence=RecurrenceInput(frequency="weekly", interval=2, weekdays=["SU"]),
    ))
    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 30))
    assert _dates(views) == [D(2026, 11, 1), D(2026, 11, 15), D(2026, 11, 29)]
    assert EventDAO(db).get_occurrence(series.id, D(2026, 11, 8)) is None


def test_once_off_date_change_keeps_saved_details(db, events):
    special = events.create(CreateEvent(
        event_type_id=_type(db, "Special Service").id, title="Good Friday", start_date=D(2027, 3, 26), start_time=T(9, 0),
    ))
    events.save_plan(special.id, D(2027, 3, 26), PlanInput(items=[PlanItemInput(item_type="reading", scripture_reference="John 19")]))
    moved = events.update_occurrence(special.id, D(2027, 3, 26), UpdateOccurrence(date=D(2027, 3, 25)))
    assert moved.date == D(2027, 3, 25)
    plan = events.get_plan(special.id, D(2027, 3, 25))
    assert plan.initialised and plan.items[0].scripture_reference == "John 19"


def test_cancel_restore_and_bulk_cancel(db, events):
    series = _sunday_service(events, db)
    cancelled = events.cancel_occurrence(series.id, D(2026, 11, 8), "Church camp")
    assert cancelled.status == "cancelled" and cancelled.cancel_reason == "Church camp"
    assert events.restore_occurrence(series.id, D(2026, 11, 8)).status == "scheduled"

    bulk = events.cancel_range(series.id, CancelRange(start=D(2026, 12, 20), end=D(2027, 1, 3), reason="Holidays"))
    assert _dates(bulk) == [D(2026, 12, 20), D(2026, 12, 27), D(2027, 1, 3)]
    views = events.list_occurrences(D(2026, 12, 13), D(2027, 1, 10))
    assert [view.status for view in views] == ["scheduled", "cancelled", "cancelled", "cancelled", "scheduled"]
    assert len(events.list_occurrences(D(2026, 12, 13), D(2027, 1, 10), include_cancelled=False)) == 2


def test_duplicate_occurrence_to_next_year_copies_plan(db, events):
    special = events.create(CreateEvent(
        event_type_id=_type(db, "Special Service").id, title="Christmas Day", start_date=D(2026, 12, 25), start_time=T(9, 0),
    ))
    events.save_plan(special.id, D(2026, 12, 25), PlanInput(items=[PlanItemInput(item_type="reading", scripture_reference="Luke 2")]))
    copy = events.duplicate_occurrence(special.id, D(2026, 12, 25), DuplicateEvent(date=D(2027, 12, 25)))
    assert copy.series_id != special.id
    assert copy.date == D(2027, 12, 25) and copy.title == "Christmas Day"
    plan = events.get_plan(copy.series_id, D(2027, 12, 25))
    assert not plan.initialised
    assert plan.items[0].scripture_reference == "Luke 2"

    series = _sunday_service(events, db)
    duplicated = events.duplicate_series(series.id, DuplicateEvent(date=D(2026, 11, 2), title="Evening Service", start_time=T(18, 0)))
    assert duplicated.title == "Evening Service" and duplicated.start_time == T(18, 0)


# Order of service

def test_template_plan_and_planned_times(db, events):
    song = Song(id=1, name="Amazing Grace", code="AG1", ccli_number="22025", song_key="G")
    preacher = Person(first_name="Ada", last_name="Lovelace", preferred_name="Addie")
    db.add_all([song, preacher])
    db.commit()
    series = _sunday_service(events, db)
    events.replace_template(series.id, TemplateInput(items=[
        PlanItemInput(item_type="song", song_id=song.id, duration_minutes=5),
        PlanItemInput(item_type="sermon", title="Grace", person_id=preacher.id, duration_minutes=30),
    ]))
    preview = events.get_plan(series.id, D(2026, 11, 15))
    assert not preview.initialised
    assert [item.planned_start for item in preview.items] == [T(9, 0), T(9, 5)]
    assert preview.items[0].song_name == "Amazing Grace"
    assert preview.items[1].person_display_name == "Addie Lovelace"
    assert events.get_occurrence(series.id, D(2026, 11, 15)).plan_item_count == 2

    saved = events.save_plan(series.id, D(2026, 11, 15), PlanInput(status="final", items=[
        PlanItemInput(item_type="song", song_id=song.id, song_key="A", duration_minutes=4),
        PlanItemInput(item_type="reading", scripture_reference="Eph 2:1-10", person_name="Guest reader", duration_minutes=3),
    ]))
    assert saved.initialised and saved.status == "final" and saved.total_minutes == 7
    assert saved.items[1].person_display_name == "Guest reader"
    assert events.get_occurrence(series.id, D(2026, 11, 15)).plan_state == "final"
    assert len(events.get_template(series.id)) == 2

    reset = events.reset_plan(series.id, D(2026, 11, 15))
    assert not reset.initialised and len(reset.items) == 2

    with pytest.raises(InvalidEventException):
        events.save_plan(series.id, D(2026, 11, 22), PlanInput(items=[PlanItemInput(item_type="song", song_id=999)]))


def test_order_of_service_only_for_service_types(db, events):
    study = events.create(CreateEvent(event_type_id=_type(db, "Bible Study").id, title="Study", start_date=D(2026, 11, 3)))
    with pytest.raises(NoOrderOfServiceException):
        events.get_plan(study.id, D(2026, 11, 3))
    assert events.get_occurrence(study.id, D(2026, 11, 3)).plan_state is None


def test_song_usage_and_ccli_report(db, events):
    grace = Song(id=1, name="Amazing Grace", code="AG1", ccli_number="22025")
    cornerstone = Song(id=2, name="Cornerstone", code="CS1", ccli_number="6158927")
    db.add_all([grace, cornerstone])
    db.commit()
    series = _sunday_service(events, db)
    for day in (D(2026, 11, 1), D(2026, 11, 8)):
        events.save_plan(series.id, day, PlanInput(items=[PlanItemInput(item_type="song", song_id=grace.id)]))
    events.save_plan(series.id, D(2026, 11, 15), PlanInput(items=[PlanItemInput(item_type="song", song_id=cornerstone.id)]))
    events.save_plan(series.id, D(2026, 11, 22), PlanInput(items=[PlanItemInput(item_type="song", song_id=cornerstone.id)]))
    events.cancel_occurrence(series.id, D(2026, 11, 22))

    usage = SongUsageService(EventDAO(db))
    rows = usage.usage(D(2026, 11, 1), D(2026, 11, 30))
    assert [(row.name, row.times_used, row.last_used) for row in rows] == [
        ("Amazing Grace", 2, D(2026, 11, 8)),
        ("Cornerstone", 1, D(2026, 11, 15)),
    ]
    detail = usage.detail(grace.id, today=D(2026, 11, 10))
    assert detail.times_used_last_12_months == 2 and detail.last_used == D(2026, 11, 8)
    csv_text = usage.ccli_csv(D(2026, 11, 1), D(2026, 11, 30))
    assert csv_text.splitlines() == [
        "Song,CCLI number,Times used,Last used",
        "Amazing Grace,22025,2,2026-11-08",
        "Cornerstone,6158927,1,2026-11-15",
    ]


def test_group_filter_and_window_limit(db, events):
    group = Group(name="Tuesday study", status="active")
    db.add(group)
    db.commit()
    events.create(CreateEvent(event_type_id=_type(db, "Bible Study").id, title="Study", group_id=group.id,
                              start_date=D(2026, 11, 3), recurrence=RecurrenceInput(frequency="weekly")))
    _sunday_service(events, db)
    views = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 14), group_id=group.id)
    assert [(view.title, view.group_name) for view in views] == [("Study", "Tuesday study"), ("Study", "Tuesday study")]
    services = events.list_occurrences(D(2026, 11, 1), D(2026, 11, 14), order_of_service_only=True)
    assert {view.title for view in services} == {"Morning Service"}
    with pytest.raises(InvalidEventException):
        events.list_occurrences(D(2026, 1, 1), D(2027, 6, 1))


# Dashboard

def test_dashboard_layout_defaults_save_and_new_widgets(db):
    user = User(email="staff@example.org", first_name="Staff", last_name="Member", password="x")
    db.add(user)
    db.commit()
    dashboard = DashboardService(db)
    assert dashboard.user_id_for(TokenData(username="Staff@Example.org")) == user.id
    assert dashboard.user_id_for(TokenData(username="nobody@example.org")) is None
    default = dashboard.layout(user.id)
    assert not default.customised
    assert [widget.id for widget in default.widgets] == list(WIDGET_IDS)

    saved = dashboard.save_layout(user.id, DashboardLayoutInput(widgets=[
        WidgetSetting(id="top_songs", visible=True),
        WidgetSetting(id="this_week", visible=False),
        WidgetSetting(id="not_a_widget", visible=True),
    ]))
    assert saved.customised
    assert [widget.id for widget in saved.widgets][:2] == ["top_songs", "this_week"]
    assert saved.widgets[1].visible is False
    assert {widget.id for widget in saved.widgets} == set(WIDGET_IDS)
    assert not dashboard.reset_layout(user.id).customised


def test_dashboard_summary_counts(db):
    ada = Person(first_name="Ada", last_name="Lovelace", lifecycle_status="member", email="ada@example.org",
                 registered_date=datetime.datetime.now())
    charles = Person(first_name="Charles", last_name="Babbage", lifecycle_status="visitor")
    db.add_all([ada, charles])
    group = Group(name="Study", status="active")
    db.add(group)
    db.flush()
    db.add(GroupMembership(group_id=group.id, person_id=ada.id, status="active"))
    db.commit()
    summary = DashboardService(db).summary()
    assert summary.people_total == 2
    assert summary.people_new_last_30_days == 1
    assert {row.status: row.count for row in summary.people_by_status} == {"member": 1, "visitor": 1}
    assert summary.people_without_email == 1
    assert summary.people_without_mobile == 2
    assert summary.people_without_group == 1
    assert summary.groups_active == 1 and summary.group_memberships_active == 1


def test_recent_song_summaries_count_past_final_services_only(db, events):
    grace = Song(id=31, name="Amazing Grace", code="A1")
    older = Song(id=32, name="Another song", code="A10")
    unused = Song(id=33, name="Unused", code="U1")
    db.add_all([grace, older, unused])
    db.commit()
    series = _sunday_service(events, db)
    dates = [
        (D(2026, 11, 1), "final", [older.id]),
        (D(2026, 11, 15), "final", [grace.id, grace.id]),
        (D(2026, 11, 22), "draft", [grace.id]),
        (D(2026, 11, 29), "final", [grace.id]),
        (D(2027, 2, 21), "final", [grace.id]),
    ]
    for date, status, songs in dates:
        events.save_plan(series.id, date, PlanInput(status=status, items=[
            PlanItemInput(item_type="song", song_id=song_id) for song_id in songs
        ]))
    events.cancel_occurrence(series.id, D(2026, 11, 29))

    result = SongUsageService(EventDAO(db)).summaries(
        [grace.id, older.id, unused.id, grace.id], before=D(2027, 2, 15)
    )
    assert [(row.song_id, row.last_used, row.times_used_last_3_months) for row in result] == [
        (grace.id, D(2026, 11, 15), 1),
        (older.id, D(2026, 11, 1), 0),
        (unused.id, None, 0),
    ]



def test_song_history_uses_selected_service_date_as_exclusive_cutoff(db, events):
    song = Song(id=31, name="Amazing Grace", code="A1")
    db.add(song)
    db.commit()
    series = _sunday_service(events, db)
    for date, status in [
        (D(2026, 12, 6), "draft"),
        (D(2026, 12, 13), "final"),
        (D(2026, 12, 20), "final"),
        (D(2026, 12, 27), "final"),
    ]:
        events.save_plan(series.id, date, PlanInput(
            status=status, items=[PlanItemInput(item_type="song", song_id=song.id)]
        ))
    usage = SongUsageService(EventDAO(db))
    early = usage.summaries([song.id], before=D(2026, 12, 10))[0]
    selected = usage.summaries([song.id], before=D(2026, 12, 20))[0]
    assert (early.last_used, early.times_used_last_3_months) == (None, 0)
    assert (selected.last_used, selected.times_used_last_3_months) == (D(2026, 12, 13), 1)



def test_song_summaries_match_next_scheduled_date_on_song_detail(db, events):
    song = Song(id=31, name="Scheduled Song", code="A1")
    other = Song(id=32, name="No plans", code="N1")
    db.add_all([song, other])
    db.commit()
    series = _sunday_service(events, db)
    for date, status in [
        (D(2026, 12, 6), "final"),
        (D(2026, 12, 13), "final"),
        (D(2026, 12, 20), "final"),
        (D(2026, 12, 27), "draft"),
        (D(2027, 1, 3), "final"),
    ]:
        events.save_plan(series.id, date, PlanInput(status=status, items=[
            PlanItemInput(item_type="song", song_id=song.id),
        ]))
    events.cancel_occurrence(series.id, D(2026, 12, 20))
    events.update_occurrence(series.id, D(2026, 12, 27), UpdateOccurrence(date=D(2026, 12, 26)))
    today = D(2026, 12, 13)
    service = SongUsageService(EventDAO(db))
    scheduled, unscheduled = service.summaries([song.id, other.id], today=today)
    assert scheduled.next_scheduled == service.detail(song.id, today=today).next_scheduled == D(2026, 12, 26)
    assert (scheduled.last_used, scheduled.times_used_last_3_months) == (D(2026, 12, 6), 1)
    assert unscheduled.next_scheduled is None


@pytest.mark.parametrize(("field", "direction", "expected"), [
    ("last_used", "asc", ["A10", "A2", "A1"]),
    ("last_used", "desc", ["A2", "A10", "A1"]),
    ("next_scheduled", "asc", ["A10", "A2", "A1"]),
    ("next_scheduled", "desc", ["A2", "A10", "A1"]),
    ("services_last_3_months", "asc", ["A1", "A10", "A2"]),
    ("services_last_3_months", "desc", ["A2", "A10", "A1"]),
])
def test_song_library_sorts_usage_before_pagination(db, events, field, direction, expected):
    from fastapi_pagination import Params
    from src.app.worship.daos.songDAO import SongDAO

    db.add_all([
        Song(id=71, code="A1", name="Sample unscheduled"),
        Song(id=72, code="A2", name="Sample frequent"),
        Song(id=73, code="A10", name="Sample older"),
        Song(id=74, code="A3", name="Not in the filtered results"),
    ])
    db.commit()
    series = _sunday_service(events, db)
    for occurrence_date, plan_status, songs in [
        (D(2026, 11, 1), "final", [73]),
        (D(2026, 11, 8), "final", [72, 72]),
        (D(2026, 11, 15), "final", [72]),
        (D(2026, 11, 22), "draft", [71]),
        (D(2026, 11, 29), "final", [71]),
        (D(2026, 12, 13), "final", [71]),
        (D(2026, 12, 20), "final", [72]),
        (D(2026, 12, 27), "draft", [73]),
    ]:
        events.save_plan(series.id, occurrence_date, PlanInput(status=plan_status, items=[
            PlanItemInput(item_type="song", song_id=song_id) for song_id in songs
        ]))
    events.cancel_occurrence(series.id, D(2026, 11, 29))
    events.cancel_occurrence(series.id, D(2026, 12, 13))
    events.update_occurrence(series.id, D(2026, 12, 27), UpdateOccurrence(date=D(2026, 12, 19)))

    dao = SongDAO(db)
    actual = []
    for page_number in (1, 2):
        page = dao.get_all_songs(
            Params(page=page_number, size=2), search="Sample", sort_by=field,
            sort_direction=direction, today=D(2026, 12, 12),
        )
        assert page.total == 3
        actual.extend(song.code for song in page.items)
    # Sorting and pagination retain each matching song exactly once.
    assert actual == expected


def test_service_leaders_use_ordinary_group_memberships(events, db):
    from fastapi import HTTPException
    from src.app.departments.models.database.models import Department
    from src.app.events.models.events import ServiceLeaderAssignment
    from src.app.rosters import leading

    leader = Person(first_name="Ada", last_name="Leader")
    nonmember = Person(first_name="Sam")
    ministry = Department(name="Sunday team", ministry_key="service-leading", roster_enabled=False)
    team = Group(name="A", department=ministry)
    db.add_all([leader, nonmember, team])
    db.flush()
    membership = GroupMembership(group=team, person_id=leader.id)
    db.add(membership)
    db.commit()
    series = _sunday_service(events, db)
    first, second = D(2026, 11, 1), D(2026, 11, 8)

    def assign(day, person_id):
        return leading.change(events, ministry, series.id, day, ServiceLeaderAssignment(person_id=person_id))

    with pytest.raises(HTTPException, match="current Service Leading member"):
        assign(first, nonmember.id)
    assign(first, leader.id)
    assert events.get_plan(series.id, first).service_leader.id == leader.id
    assert not events.get_plan(series.id, first).initialised
    assert events.get_plan(series.id, second).service_leader is None
    events.save_plan(series.id, first, PlanInput(status="final", items=[PlanItemInput(item_type="prayer", title="Opening")]))
    membership.status = "inactive"
    db.commit()
    assert events.get_plan(series.id, first).service_leader.id == leader.id
    with pytest.raises(HTTPException, match="current Service Leading member"):
        assign(second, leader.id)
    assign(first, None)
    unchanged = events.get_plan(series.id, first)
    assert unchanged.service_leader is None
    assert unchanged.status == "final"
    assert unchanged.items[0].title == "Opening"


def test_service_theme_is_per_occurrence_and_older_plan_updates_preserve_it(events, db):
    series = _sunday_service(events, db)
    date = D(2026, 11, 1)
    next_sunday = D(2026, 11, 8)
    items = [PlanItemInput(item_type="sermon", title="No Condemnation", scripture_reference="Romans 8:1")]
    assert events.get_plan(series.id, date).service_theme is None
    saved = events.save_plan(series.id, date, PlanInput(items=items, service_theme=" Assurance "))
    assert saved.service_theme == "Assurance"
    assert saved.items[0].scripture_reference == "Romans 8:1"
    assert events.get_plan(series.id, next_sunday).service_theme is None
    assert events.save_plan(series.id, date, PlanInput(items=items, status="final")).service_theme == "Assurance"
    assert events.save_plan(series.id, date, PlanInput(items=items, service_theme=None)).service_theme is None


def test_linked_sermon_is_canonical_and_stale_updates_fail(events, db):
    from fastapi import HTTPException
    from src.app.sermons.models import Sermon

    service = _sunday_service(events, db)
    date = D(2026, 11, 1)
    row = PlanItemInput(item_type="sermon", title="The old title", scripture_reference="Romans 8:1",
                        duration_minutes=25, notes="For the service team")
    initial = events.save_plan(service.id, date, PlanInput(items=[row])).items[0]
    sermon = db.get(Sermon, initial.sermon_id)
    sermon.title = "Edited in the library"
    sermon.manuscript = "Private content"
    sermon.revision += 1
    db.commit()
    view = events.get_plan(service.id, date)
    assert view.items[0].title == "Edited in the library"
    assert "Private content" not in view.model_dump_json()
    assert view.items[0].duration_minutes == 25
    with pytest.raises(HTTPException, match="edited elsewhere"):
        events.save_plan(service.id, date, PlanInput(items=[PlanItemInput(
            sermon_id=sermon.id, sermon_revision=initial.sermon_revision,
            item_type="sermon", title="Stale text")]))
    db.rollback()
    updated = events.save_plan(service.id, date, PlanInput(items=[PlanItemInput(
        sermon_id=sermon.id, sermon_revision=view.items[0].sermon_revision,
        item_type="sermon", title="Edited in the service", duration_minutes=29)]))
    assert updated.items[0].sermon_id == sermon.id
    assert db.get(Sermon, sermon.id).title == "Edited in the service"
    events.reset_plan(service.id, date)
    assert db.get(Sermon, sermon.id).manuscript == "Private content"


def test_group_assignments_survive_saving_and_copying_service_items(db, events):
    from src.app.events.models.events import NamedTemplateInput
    from src.app.events.routers.named_template import create_template, read_template

    first = Group(name="Worship team A")
    second = Group(name="Worship team B")
    db.add_all([first, second])
    db.commit()
    series = _sunday_service(events, db)
    date = D(2026, 11, 1)
    item = PlanItemInput(item_type="song", title="Opening hymn", assigned_group_id=second.id,
                         person_name="Guest musician")
    events.replace_template(series.id, TemplateInput(items=[item]))
    assert events.get_plan(series.id, date).items[0].assigned_group_name == "Worship team B"
    saved = events.save_plan(series.id, date, PlanInput(status="final", items=[item]))
    assert saved.items[0].assigned_group_id == second.id
    assert saved.items[0].person_display_name == "Guest musician"

    from src.app.access.service import bootstrap_superadmin
    admin = User(email="template-admin@example.test", password="not-used", enabled=True)
    db.add(admin)
    db.flush()
    bootstrap_superadmin(db, admin.id)
    row = create_template(NamedTemplateInput(name="Communion", items=[item]), db, admin)
    assert row.items[0].assigned_group_id == second.id
    second.name = "Evening worship team"
    db.commit()
    assert read_template(row.id, db, admin).items[0].assigned_group_name == "Evening worship team"
    assert events.get_plan(series.id, date).items[0].assigned_group_name == "Evening worship team"
    with pytest.raises(InvalidEventException, match="No group"):
        events.save_plan(series.id, date, PlanInput(items=[item.model_copy(update={"assigned_group_id": 9999})]))
    assert events.get_plan(series.id, date).items[0].assigned_group_id == second.id

    cleared = events.save_plan(series.id, date, PlanInput(items=[item.model_copy(update={"assigned_group_id": None})]))
    assert cleared.items[0].assigned_group_id is None
    assert cleared.items[0].person_display_name == "Guest musician"


def test_worship_team_is_a_per_service_song_default_not_an_override(db, events):
    team, other = worship_groups(db, "Worship team A", "Worship team B")
    db.add_all([team, other])
    db.commit()
    series = _sunday_service(events, db)
    date = D(2026, 11, 1)
    rows = [
        PlanItemInput(item_type="song", title="Opening hymn"),
        PlanItemInput(item_type="song", title="Closing hymn", assigned_group_id=other.id),
        PlanItemInput(item_type="song", title="Quiet response", skip_worship_team_default=True),
        PlanItemInput(item_type="reading", scripture_reference="Romans 8"),
    ]
    api = lambda items, **fields: events.save_plan(series.id, date, PlanInput(items=items, **fields))
    plan = api(rows, worship_team_group_id=team.id)
    assert plan.worship_team_group_name == team.name
    assert [i.effective_group_id for i in plan.items] == [team.id, other.id, None, None]
    assert plan.items[0].assigned_group_id is None
    assert api(rows).worship_team_group_id == team.id  # older clients omit the new field
    plan = api(rows + [PlanItemInput(item_type="song", title="New hymn")], worship_team_group_id=other.id, status="final")
    assert [i.effective_group_id for i in plan.items] == [other.id, other.id, None, None, other.id]
    assert events.get_plan(series.id, D(2026, 11, 8)).worship_team_group_id is None
    copied = events.duplicate_occurrence(series.id, date, DuplicateEvent(date=D(2026, 11, 9)))
    copied_plan = events.get_plan(copied.series_id, D(2026, 11, 9))
    assert copied_plan.worship_team_group_id == other.id
    assert [i.effective_group_id for i in copied_plan.items] == [other.id, other.id, None, None, other.id]
    assert [i.effective_group_id for i in api(rows, worship_team_group_id=None).items] == [None, other.id, None, None]
    with pytest.raises(InvalidEventException, match="active group"):
        api(rows, worship_team_group_id=9999)


def test_assignment_response_and_leader_cue_survive_reorder_and_save(db, events):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    reading = {
        "item_type": "reading", "person_name": "Guest reader", "scripture_reference": "Psalm 23",
        "leader_cue": "Pause after the reading.",
        "assignment_response": {
            "status": "confirmed", "note": "  I'll read from the lectern.  ",
            "assignee": {"person_name": "Guest reader"},
        },
    }
    prayer = {"item_type": "prayer", "title": "Pastoral prayer"}
    saved = events.save_plan(series.id, day, PlanInput(items=[reading, prayer]))
    assert saved.items[0].assignment_response.note == "I'll read from the lectern."
    assert saved.items[0].leader_cue == "Pause after the reading."
    events.save_plan(series.id, day, PlanInput(items=[prayer, reading]))
    reloaded = events.get_plan(series.id, day)
    assert reloaded.items[0].assignment_response is None
    assert reloaded.items[1].assignment_response.status == "confirmed"
    assert reloaded.items[1].leader_cue == "Pause after the reading."

    replacement = {**reading, "person_name": "New reader"}
    assert events.save_plan(series.id, day, PlanInput(items=[replacement])).items[0].assignment_response is None


def test_song_response_follows_effective_worship_team_and_drops_on_override(db, events):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    first, second = worship_groups(db, "Worship team A", "Worship team B")
    db.add_all([first, second])
    db.commit()
    song = {
        "item_type": "song", "title": "Doxology",
        "assignment_response": {"status": "question", "note": "Which key?", "assignee": {"group_id": first.id}},
    }
    team_key = "worship_team_group_id"
    saved = events.save_plan(series.id, day, PlanInput(**{team_key: first.id}, items=[song]))
    assert saved.items[0].assignment_response.status == "question"
    changed = events.save_plan(series.id, day, PlanInput(**{team_key: second.id}, items=[song]))
    assert changed.items[0].assignment_response is None
    restored = events.save_plan(series.id, day, PlanInput(**{team_key: first.id}, items=[song]))
    assert restored.items[0].assignment_response.status == "question"
    skipped = events.save_plan(series.id, day, PlanInput(
        **{team_key: first.id}, items=[{**song, "skip_worship_team_default": True}],
    ))
    assert skipped.items[0].assignment_response is None


def test_assignment_response_never_copies_to_templates_or_duplicated_plan(db, events):
    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    item = {
        "item_type": "reading", "person_name": "Guest reader", "leader_cue": "Pause.",
        "assignment_response": {
            "status": "issue", "note": "Can't read this Sunday.",
            "assignee": {"person_name": "Guest reader"},
        },
    }
    template_rows = events.replace_template(series.id, TemplateInput(items=[item]))
    assert template_rows[0].assignment_response is None
    assert template_rows[0].leader_cue == "Pause."
    saved = events.save_plan(series.id, day, PlanInput(items=[item]))
    assert saved.items[0].assignment_response.status == "issue"
    duplicated = events.duplicate_occurrence(series.id, day, DuplicateEvent(date=D(2026, 11, 2)))
    duplicate_plan = events.get_plan(duplicated.series_id, duplicated.original_date)
    assert duplicate_plan.items[0].assignment_response is None
    assert duplicate_plan.items[0].leader_cue == "Pause."
    later = events.get_plan(series.id, D(2026, 11, 8))
    assert later.items[0].assignment_response is None
    assert later.items[0].leader_cue == "Pause."


def test_roster_published_months_ahead_autolinks_first_draft(events, db):
    from src.app.departments.models.database.models import Department
    from src.app.rosters.models import DutyAssignment
    from src.app.rosters.service import auto_accept

    series = _sunday_service(events, db)
    day = D(2027, 2, 7)
    ministry = Department(name="Scripture team", ministry_key="corporate-bible-reading", roster_enabled=True)
    reader = Person(first_name="Anna", last_name="Reader")
    db.add_all([ministry, reader])
    db.flush()
    slot = DutyAssignment(department_id=ministry.id, person_id=reader.id, label="Scripture reading",
                          plan_item_kind="reading", service_series_id=series.id, service_original_date=day)
    db.add(slot)
    auto_accept(slot)
    db.commit()
    assert slot.response == "accepted" and slot.response_source == "automatic"
    events.replace_template(series.id, TemplateInput(items=[PlanItemInput(item_type="corporate_reading")]))
    preview = events.get_plan(series.id, day)
    assert not preview.initialised
    assert preview.items[0].roster_assignment_id == slot.id
    assert preview.leader_slot_id is None and preview.leader_response_expected is None
    assert preview.roster_duties[0].id == slot.id
    assert preview.roster_duties[0].response is None and preview.roster_duties[0].response_expected is False
    plan = events.save_plan(series.id, day, PlanInput(items=[
        PlanItemInput(item_type="reading", title="Call to worship"),
        PlanItemInput(item_type="corporate_reading"),
    ]))
    assert plan.items[0].item_type == "reading" and plan.items[0].person_id is None
    assert plan.items[0].roster_assignment_id is None
    assert plan.items[1].person_id == reader.id and plan.items[1].roster_assignment_id == slot.id

    manual = events.save_plan(series.id, day, PlanInput(items=[PlanItemInput(item_type="corporate_reading", person_name="Guest")]))
    assert manual.items[0].person_id == reader.id
    assert manual.items[0].roster_assignment_id == slot.id

    multi = events.save_plan(series.id, day, PlanInput(items=[
        PlanItemInput(item_type="corporate_reading"), PlanItemInput(item_type="corporate_reading"),
    ]))
    assert all(item.person_id is None for item in multi.items)

    from src.app.events.models.events import OccurrencePlanItemInput
    # Old clients and existing linked rows remain compatible.
    linked = OccurrencePlanItemInput(item_type="reading", person_id=reader.id, roster_assignment_id=slot.id)
    final = events.save_plan(series.id, day, PlanInput(status="final", items=[linked]))
    assert final.items[0].roster_assignment_id == slot.id
    assert final.items[0].item_type == "corporate_reading"
    legacy_save = events.save_plan(series.id, day, PlanInput(status="final", items=[
        OccurrencePlanItemInput(item_type="corporate_reading", person_id=reader.id),
    ]))
    assert legacy_save.items[0].roster_assignment_id == slot.id
    ministry.roster_enabled = False
    db.commit()
    disabled = events.get_plan(series.id, day)
    assert disabled.items[0].person_id == reader.id and disabled.items[0].roster_assignment_id == slot.id
    assert not disabled.roster_duties and slot.state == "published"
    ministry.roster_enabled = True
    db.commit()
    assert events.get_plan(series.id, day).roster_duties[0].id == slot.id
    slot.state = "cancelled"
    db.commit()
    after = events.get_plan(series.id, day)
    assert after.items[0].person_id == reader.id
    assert not after.roster_duties


def test_final_plan_new_reading_uses_live_roster(events, db):
    from src.app.departments.models.database.models import Department
    from src.app.events.models.events import OccurrencePlanItemInput
    from src.app.rosters.models import DutyAssignment
    from src.app.rosters.service import auto_accept

    series = _sunday_service(events, db)
    day = D(2027, 2, 7)
    ministry = Department(name="Scripture team", ministry_key="corporate-bible-reading", roster_enabled=True)
    reader = Person(first_name="Anna", last_name="Reader")
    substitute = Person(first_name="Daniel", last_name="Reader")
    db.add_all([ministry, reader, substitute])
    db.flush()
    events.save_plan(series.id, day, PlanInput(status="final", items=[PlanItemInput(item_type="prayer")]))
    slot = DutyAssignment(department_id=ministry.id, person_id=reader.id, label="Scripture reading",
                          plan_item_kind="reading", service_series_id=series.id, service_original_date=day)
    auto_accept(slot)
    db.add(slot)
    db.commit()

    saved = events.save_plan(series.id, day, PlanInput(status="final", items=[
        PlanItemInput(item_type="prayer"), PlanItemInput(item_type="corporate_reading", scripture_reference="John 1:1–14"),
    ]))
    assert saved.status == "final"
    assert saved.items[1].person_id == reader.id
    assert saved.items[1].roster_assignment_id == slot.id

    slot.person_id = substitute.id
    db.commit()
    after = events.get_plan(series.id, day)
    assert after.items[1].person_id == substitute.id
    assert after.roster_duties[0].person_id == substitute.id
    keep = OccurrencePlanItemInput(item_type="corporate_reading", person_id=reader.id, roster_assignment_id=slot.id)
    assert events.save_plan(series.id, day, PlanInput(status="final", items=[keep])).items[0].person_id == substitute.id
    switch = keep.model_copy(update={"person_id": substitute.id})
    replaced = events.save_plan(series.id, day, PlanInput(status="final", items=[switch]))
    assert replaced.status == "final"
    assert replaced.items[0].person_id == substitute.id
    assert replaced.items[0].roster_assignment_id == slot.id


def test_roster_leader_can_publish_own_ministry_without_directory_access(events, db):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from src.app.departments.models.database.models import AppRole, Department, DepartmentPerson, RoleAssignment
    from src.app.rosters import router

    ministry = Department(name="Scripture team", ministry_key="corporate-bible-reading", roster_enabled=True)
    other = Department(name="Hospitality", ministry_key="hospitality", roster_enabled=True)
    leader = Person(first_name="Roster", last_name="Leader")
    reader = Person(first_name="Rostered", last_name="Reader")
    unlisted = Person(first_name="Other", last_name="Person")
    db.add_all([ministry, other, leader, reader, unlisted])
    db.flush()
    role = AppRole(name="Reader Lead", kind="ministry_leader", department_id=ministry.id)
    db.add(role)
    db.flush()
    db.add_all([
        RoleAssignment(role_id=role.id, person_id=leader.id, scope_key="ministry"),
        DepartmentPerson(department_id=ministry.id, person_id=reader.id),
    ])
    db.commit()
    actor = SimpleNamespace(user_id=101, person_id=leader.id)
    assert router.accessible_rosters(actor, events) == [{"id": ministry.id, "name": "Scripture team", "ministry_type": "corporate-bible-reading"}]
    series = _sunday_service(events, db, recurrence=None)
    scheduled = D(2026, 11, 1)
    request = router.DutyInput(label="Reading", service_series_id=series.id, service_original_date=scheduled,
                               person_id=reader.id, plan_item_kind="reading", note="  Romans 8:1–11  ")
    with pytest.raises(HTTPException) as exc:
        router.create_slot(other.id, request, actor, events)
    assert exc.value.status_code == 403
    with pytest.raises(HTTPException) as exc:
        router.valid_choice(events, other, request)
    assert exc.value.status_code == 422
    with pytest.raises(HTTPException) as exc:
        router.create_slot(ministry.id, request.model_copy(update={"person_id": unlisted.id}), actor, events)
    assert exc.value.status_code == 422
    draft = router.create_slot(ministry.id, request, actor, events)
    assert draft["state"] == "draft"
    assert draft["note"] == "Romans 8:1–11"
    assert not events.get_plan(series.id, scheduled).roster_duties
    events.save_plan(series.id, scheduled, PlanInput(status="final", items=[PlanItemInput(item_type="corporate_reading")]))
    result = router.publish(ministry.id, router.Batch(slots=[{"id": draft["id"], "revision": draft["revision"]}]), actor, events)
    assert result[0]["response_source"] is None and result[0]["response"] is None
    assert events.get_plan(series.id, scheduled).roster_duties[0].person_id == reader.id
    assert events.get_plan(series.id, scheduled).roster_duties[0].note == "Romans 8:1–11"
    from src.app.rosters.models import DutyAssignment
    duty = db.get(DutyAssignment, draft["id"])
    duty.replies[0].response = "accepted"
    db.commit()
    edit = router.DutyChange(**{**request.model_dump(), "note": "Romans 8:12–17", "revision": result[0]["revision"]})
    edited = router.edit_slot(ministry.id, duty.id, edit, actor, events)
    assert (edited["note"], edited["state"], edited["response"]) == ("Romans 8:12–17", "published", "accepted")
    # An older client omitting the new field must not erase it.
    legacy = router.DutyChange(**request.model_dump(exclude={"note"}), revision=edited["revision"])
    edited = router.edit_slot(ministry.id, duty.id, legacy, actor, events)
    assert edited["note"] == "Romans 8:12–17"
    clear = router.DutyChange(**{**request.model_dump(), "note": "  ", "revision": edited["revision"]})
    edited = router.edit_slot(ministry.id, duty.id, clear, actor, events)
    assert (edited["note"], edited["state"], edited["response"]) == (None, "published", "accepted")
    occurrence = events.dao.get_occurrence(series.id, scheduled)
    assert occurrence.plan_status == "final"
    assert events.dao.occurrence_items(occurrence.id)[0].person_id == reader.id
    moved = D(2026, 11, 2)
    events.update_occurrence(series.id, scheduled, UpdateOccurrence(date=moved))
    assert events.get_plan(series.id, moved).roster_duties[0].id == draft["id"]


def test_quick_reading_entry_saves_only_complete_batches_and_preserves_existing_rosters(events, db):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from sqlalchemy import select
    from src.app.departments.models.database.models import AppRole, Department, DepartmentPerson, RoleAssignment
    from src.app.rosters import router
    from src.app.rosters.models import DutyAssignment

    ministry = Department(name="Scripture team", ministry_key="corporate-bible-reading", roster_enabled=True)
    leader = Person(first_name="Roster", last_name="Leader")
    reader = Person(first_name="Rostered", last_name="Reader")
    outsider = Person(first_name="Not", last_name="Rostered")
    db.add_all([ministry, leader, reader, outsider])
    db.flush()
    role = AppRole(name="Readings Coordinator", kind="ministry_leader", department_id=ministry.id)
    db.add(role)
    db.flush()
    db.add_all([
        RoleAssignment(role_id=role.id, person_id=leader.id, scope_key="ministry"),
        DepartmentPerson(department_id=ministry.id, person_id=reader.id),
    ])
    db.commit()
    actor = SimpleNamespace(user_id=102, person_id=leader.id)
    series = _sunday_service(events, db)
    def reading(day, person_id=reader.id):
        return {"service_series_id": series.id, "service_original_date": day, "person_id": person_id}
    invalid = router.QuickReadings(readings=[reading(D(2026, 11, 1)), reading(D(2026, 11, 8), outsider.id)])
    with pytest.raises(HTTPException) as exc:
        router.create_readings(ministry.id, invalid, actor, events)
    assert exc.value.status_code == 422
    assert not list(db.scalars(select(DutyAssignment)))
    valid = router.QuickReadings(readings=[{**reading(D(2026, 11, 1)), "note":"Psalm 23"}, reading(D(2027, 2, 7))])
    saved = router.create_readings(ministry.id, valid, actor, events)
    assert [row["state"] for row in saved] == ["draft", "draft"]
    assert [row["note"] for row in saved] == ["Psalm 23", None]
    overlap = router.QuickReadings(readings=[reading(D(2026, 11, 8)), reading(D(2027, 2, 7))])
    with pytest.raises(HTTPException) as exc:
        router.create_readings(ministry.id, overlap, actor, events)
    assert exc.value.status_code == 409
    assert len(list(db.scalars(select(DutyAssignment)))) == 2


def test_service_leader_cannot_replace_linked_final_reader_without_ministry_write_scope(events, db):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from sqlalchemy import select
    from src.app.access.models import PersonRole, Role
    from src.app.access.service import bootstrap_superadmin
    from src.app.departments.models.database.models import Department, DepartmentPerson
    from src.app.events.models.events import OccurrencePlanItemInput
    from src.app.rosters import router
    from src.app.rosters.models import DutyAssignment

    series = _sunday_service(events, db)
    day = D(2027, 2, 7)
    ministry = Department(name="Scripture team", ministry_key="corporate-bible-reading", roster_enabled=True)
    leader = Person(first_name="Service", last_name="Leader")
    reader = Person(first_name="Anna", last_name="Reader")
    other = Person(first_name="Daniel", last_name="Reader")
    guest = Person(first_name="Guest", last_name="Reader")
    db.add_all([ministry, leader, reader, other, guest])
    db.flush()
    db.add(User(email="admin@flocki.org", first_name="Demo", last_name="Admin", password="test"))
    db.flush()
    bootstrap_superadmin(db)
    role = db.scalar(select(Role).where(Role.key == "service-leader"))
    db.add(PersonRole(person_id=leader.id, role_id=role.id))
    db.add_all([DepartmentPerson(department_id=ministry.id, person_id=p.id) for p in (reader, other)])
    slot = DutyAssignment(department_id=ministry.id, person_id=reader.id, label="Scripture reading",
                          plan_item_kind="reading", service_series_id=series.id, service_original_date=day)
    from src.app.rosters.service import auto_accept
    auto_accept(slot)
    db.add(slot)
    db.commit()
    actor = SimpleNamespace(user_id=None, person_id=leader.id)
    with pytest.raises(HTTPException) as e:
        router.require_roster(db, actor, ministry.id, write=True)
    assert e.value.status_code == 403
    plan = events.save_plan(series.id, day, PlanInput(status="final", items=[
        PlanItemInput(item_type="corporate_reading", scripture_reference="John 1:1–14"),
        PlanItemInput(item_type="prayer", title="Prayer for the congregation"),
    ]))
    item_id = plan.items[0].id
    with pytest.raises(HTTPException) as denied:
        router.service_reader_options(series.id, day, item_id, slot.id, actor, events)
    assert denied.value.status_code == 403
    with pytest.raises(HTTPException) as denied:
        router.replace_service_reader(series.id, day, item_id, slot.id,
                                      router.ReaderReplacement(revision=slot.revision, person_id=other.id), actor, events)
    assert denied.value.status_code == 403
    saved = events.save_plan(series.id, day, PlanInput(status="final", items=[
        OccurrencePlanItemInput(item_type="corporate_reading", person_id=guest.id),
    ]), actor=actor, authorize=True)
    assert saved.items[0].person_id == reader.id and saved.items[0].roster_assignment_id == slot.id
    assert slot.person_id == reader.id and slot.revision == 1


def test_service_plan_sections_and_simultaneous_song_survive_copy_and_save(db, events):
    series = _sunday_service(events, db)
    layout = [
        PlanItemInput(item_type="prayer", title="Welcome", duration_minutes=2, section_id="open", section_title="Opening"),
        PlanItemInput(item_type="reading", title="Call to worship", duration_minutes=3, section_id="open", section_title="Opening"),
        PlanItemInput(item_type="offering", duration_minutes=4, timing_key="offer"),
        PlanItemInput(item_type="song", title="All Sufficient Merit", song_key="D", duration_minutes=4, during_item_key="offer"),
        PlanItemInput(item_type="corporate_reading", duration_minutes=4),
    ]
    events.replace_template(series.id, TemplateInput(items=layout))
    before = events.get_plan(series.id, D(2026, 11, 1))
    assert before.items[0].section_title == "Opening"
    assert [row.planned_start for row in before.items] == [T(9), T(9, 2), T(9, 5), T(9, 5), T(9, 9)]
    assert before.total_minutes == 13
    events.save_plan(series.id, D(2026, 11, 1), PlanInput(status="final", items=layout))
    saved = events.get_plan(series.id, D(2026, 11, 1))
    assert saved.status == "final" and saved.total_minutes == 13
    assert saved.items[0].section_id == "open"
    assert saved.items[3].during_item_key == "offer" and saved.items[3].song_key == "D"
    assert saved.items[3].planned_start == saved.items[2].planned_start
    detached = layout.copy()
    detached[3] = detached[3].model_copy(update={"during_item_key": None})
    assert events.save_plan(series.id, D(2026, 11, 1), PlanInput(items=detached)).total_minutes == 17


def test_layout_rejects_split_sections_and_misdirected_songs():
    from pydantic import ValidationError
    from src.app.events.models.events import NamedTemplateInput

    call = {"item_type": "reading", "section_id": "a", "section_title": "Opening"}
    with pytest.raises(ValidationError, match="continuous group"):
        PlanInput(items=[call, {"item_type": "prayer"}, call])
    with pytest.raises(ValidationError, match="stay directly below"):
        TemplateInput(items=[{"item_type": "offering", "timing_key": "a"}, {"item_type": "prayer"},
                             {"item_type": "song", "during_item_key": "a"}])
    with pytest.raises(ValidationError, match="stay directly below"):
        NamedTemplateInput(name="Example", items=[{"item_type": "offering", "timing_key": "a"},
                                                  {"item_type": "prayer", "during_item_key": "a"}])


def test_preaching_roster_owns_assignment_on_the_right_service_even_when_finalised(db, events):
    from fastapi import HTTPException
    from src.app.departments.models.database.models import Department, DepartmentPerson
    from src.app.events.models.events import OccurrencePlanItemInput
    from src.app.rosters.models import DutyAssignment
    from src.app.rosters.service import auto_accept

    day = D(2026, 11, 1)
    service = _sunday_service(events, db)
    other_service = _sunday_service(events, db, title="Evening Service", start_time=T(18), end_time=T(19))
    ministry = Department(name="Sunday speakers", ministry_key="preaching", roster_enabled=True)
    anna = Person(first_name="Anna", last_name="Preacher")
    sam = Person(first_name="Sam", last_name="Preacher")
    outsider = Person(first_name="A Guest", last_name="Preacher")
    db.add_all([ministry, anna, sam, outsider]); db.flush()
    db.add_all([DepartmentPerson(department_id=ministry.id, person_id=p.id) for p in (anna, sam)])
    slot = DutyAssignment(department_id=ministry.id, service_series_id=service.id, service_original_date=day,
                          label="Preach", person_id=anna.id)
    evening = DutyAssignment(department_id=ministry.id, service_series_id=other_service.id, service_original_date=day,
                             label="Preach", person_id=sam.id)
    db.add_all([slot, evening])
    auto_accept(slot)
    auto_accept(evening)
    db.commit()

    assert events.get_plan(service.id, day).rostered_preacher.person_id == anna.id
    assert events.get_plan(other_service.id, day).rostered_preacher.person_id == sam.id
    first = events.save_plan(service.id, day, PlanInput(items=[PlanItemInput(item_type="sermon", title="Grace")]))
    assert first.items[0].person_id == anna.id
    row = first.items[0]
    revised = OccurrencePlanItemInput(item_type="sermon", title=row.title, person_id=sam.id,
                                     sermon_id=row.sermon_id, sermon_revision=row.sermon_revision)
    draft = events.save_plan(service.id, day, PlanInput(items=[revised]))
    assert draft.items[0].person_id == anna.id and draft.rostered_preacher.person_id == anna.id
    command = dict(status="final", items=[revised.model_dump()])
    done = events.save_plan(service.id, day, PlanInput(**command, preaching_roster_version={"assignment_id": slot.id, "revision": 1}))
    assert done.status == "final" and done.rostered_preacher.person_id == anna.id
    assert slot.person_id == anna.id and slot.revision == 1
    assert evening.person_id == sam.id and evening.revision == 1
    guest = done.items[0].model_dump()
    guest.update(person_id=outsider.id, person_name=None)
    plan = events.save_plan(service.id, day, PlanInput(status="final", items=[guest]))
    assert plan.items[0].person_id == anna.id and plan.rostered_preacher.person_id == anna.id
    assert slot.revision == 1


def test_preaching_roster_does_not_guess_when_multiple_are_published(db, events):
    from src.app.departments.models.database.models import Department
    from src.app.rosters.models import DutyAssignment
    from src.app.rosters.service import auto_accept

    day = D(2026, 11, 1)
    service = _sunday_service(events, db)
    ministry = Department(name="Preaching", ministry_key="preaching", roster_enabled=True)
    people = [Person(first_name=name, last_name="Example") for name in ("Anna", "Sam")]
    db.add_all([ministry, *people]); db.flush()
    for person in people:
        slot = DutyAssignment(department_id=ministry.id, service_series_id=service.id,
                              service_original_date=day, label="Preach", person_id=person.id)
        auto_accept(slot)
        db.add(slot)
    db.commit()
    result = events.save_plan(service.id, day, PlanInput(items=[PlanItemInput(item_type="sermon", title="Grace")]))
    assert result.rostered_preacher is None and result.items[0].person_id is None


def test_quick_entry_for_any_enabled_roster_supports_teams_and_standalone_dates(events, db):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from sqlalchemy import select
    from src.app.departments.models.database.models import AppRole, Department, DepartmentPerson, RoleAssignment
    from src.app.groups.models.database.models import Group
    from src.app.rosters import router
    from src.app.rosters.models import DutyAssignment

    ministry = Department(name="Welcome", ministry_key="hospitality", roster_enabled=True)
    disabled = Department(name="Outreach", ministry_key="custom-outreach", roster_enabled=False)
    leader = Person(first_name="Ministry", last_name="Leader")
    volunteer = Person(first_name="Volunteer", last_name="One")
    db.add_all([ministry, disabled, leader, volunteer])
    db.flush()
    team = Group(name="Welcome Team A", department_id=ministry.id)
    outside = Group(name="Outside Team", department_id=disabled.id)
    roles = [AppRole(name=m.name, kind="ministry_leader", department_id=m.id) for m in (ministry, disabled)]
    db.add_all([team, outside, *roles, DepartmentPerson(department_id=ministry.id, person_id=volunteer.id)])
    db.flush()
    db.add_all([RoleAssignment(role_id=role.id, person_id=leader.id, scope_key="ministry") for role in roles])
    db.commit()
    actor = SimpleNamespace(user_id=102, person_id=leader.id)
    series = _sunday_service(events, db)
    service_duty = router.DutyInput(label="Welcome", service_series_id=series.id,
                                   service_original_date=D(2026, 11, 1), group_id=team.id)
    weekly_duty = router.DutyInput(label="Set up", duty_date=D(2026, 11, 5), start_time=T(18, 0),
                                  person_id=volunteer.id)

    def post(*rows, target=ministry.id, who=actor):
        return router.create_quick_assignments(target, router.QuickAssignments(assignments=list(rows)), who, events)

    for rows, target, who, expected in [
        ([service_duty], disabled.id, actor, 404),
        ([service_duty], ministry.id, SimpleNamespace(user_id=103, person_id=volunteer.id), 403),
        ([service_duty, service_duty], ministry.id, actor, 422),
        ([weekly_duty, service_duty.model_copy(update={"group_id": outside.id})], ministry.id, actor, 422),
        ([weekly_duty, service_duty.model_copy(update={"service_original_date": D(2026, 11, 2)})],
         ministry.id, actor, 404),
    ]:
        with pytest.raises(HTTPException) as exc:
            post(*rows, target=target, who=who)
        assert exc.value.status_code == expected
        assert not list(db.scalars(select(DutyAssignment)))

    saved = post(service_duty, weekly_duty)
    assert [(r["assignee_name"], r["state"], r["plan_item_kind"]) for r in saved] == [
        ("Welcome Team A", "draft", None), ("Volunteer One", "draft", None)
    ]
    assert saved[1]["start_time"] == T(18, 0)

    for conflict in [service_duty, weekly_duty]:
        with pytest.raises(HTTPException) as exc:
            post(weekly_duty.model_copy(update={"duty_date": D(2026, 11, 12)}), conflict)
        assert exc.value.status_code == 409
        assert len(list(db.scalars(select(DutyAssignment)))) == 2

    published = router.publish(ministry.id, router.Batch(slots=[
        {"id": row["id"], "revision": row["revision"]} for row in saved
    ]), actor, events)
    assert all(row["state"] == "published" for row in published)
    row = published[1]
    router.cancel_slot(ministry.id, row["id"], router.SlotVersion(id=row["id"], revision=row["revision"]), actor, events)
    assert post(weekly_duty)[0]["state"] == "draft"


def test_ccli_report_keeps_editable_cells_as_spreadsheet_text(db, events):
    import csv
    import io

    title, ccli = '  + Grace, "Refrain"\nSecond line', '\t＠123'
    song = Song(id=1, name=title, code="GR1", ccli_number=ccli)
    db.add(song)
    db.commit()
    service = _sunday_service(events, db)
    day = D(2026, 11, 1)
    events.save_plan(service.id, day, PlanInput(items=[PlanItemInput(item_type="song", song_id=song.id)]))
    usage = SongUsageService(EventDAO(db))
    rows = list(csv.reader(io.StringIO(usage.ccli_csv(day, day))))
    assert rows == [
        ["Song", "CCLI number", "Times used", "Last used"],
        ["'" + title, "'" + ccli, "1", "2026-11-01"],
    ]
    assert usage.usage(day, day)[0].name == title


def test_public_event_settings(events, db):
    from src.app.events.models.events import UpdateEventSeries

    with pytest.raises(InvalidEventException):
        _sunday_service(events, db, website_immediate=True)
    series = _sunday_service(events, db, website_public=True, website_immediate=True, website_details="Join us")
    assert series.website_public and series.website_immediate
    assert events.get_occurrence(series.id, series.start_date).website_details == "Join us"
    events.update_series(series.id, UpdateEventSeries(website_public=False))
    saved = events.get_occurrence(series.id, series.start_date)
    assert not saved.website_public and not saved.website_immediate
    with pytest.raises(InvalidEventException):
        events.update_series(series.id, UpdateEventSeries(website_immediate=True))


def test_calendar_creation_and_first_service_finalisation_publish_domain_events(events, db, monkeypatch):
    from src.app.domain_events import registry

    published = []

    def publish(session, key, **ids):
        assert session is db and session.in_transaction()
        published.append((key, ids))

    monkeypatch.setattr(registry, "publish", publish)
    team, = worship_groups(db, "New Worship Team")
    series = _sunday_service(events, db, group_id=team.id)
    day = D(2026, 11, 1)
    events.save_plan(series.id, day, PlanInput(status="draft", items=[]))
    events.save_plan(series.id, day, PlanInput(status="final", worship_team_group_id=team.id, items=[]))
    occurrence = events.dao.get_occurrence(series.id, day)
    events.save_plan(series.id, day, PlanInput(status="draft", items=[]))
    events.save_plan(series.id, day, PlanInput(status="final", items=[]))
    assert occurrence.worship_team_group_id == team.id
    assert published == [
        ("calendar.event_created", dict(entity_id=series.id, actor_id=None, scope_id=team.id)),
        ("service_plan.finalized", dict(entity_id=occurrence.id, actor_id=None, scope_id=None)),
    ]


def test_final_service_notification_includes_running_order_and_sermon(events, db, monkeypatch):
    from src.app.domain_events import content, dispatch
    from src.app.domain_events.models import DomainEvent

    series = _sunday_service(events, db)
    day = D(2026, 11, 1)
    events.save_plan(series.id, day, PlanInput(status="final", service_theme="Thanksgiving", items=[
        PlanItemInput(item_type="prayer", title="Opening prayer", person_name="Jane", duration_minutes=5),
        PlanItemInput(item_type="sermon", title="Faith and hope", scripture_reference="Romans 5:1-5",
                      person_name="David", notes="PRIVATE NOTES", duration_minutes=35),
        PlanItemInput(item_type="song", title="Amazing Grace", song_key="G", duration_minutes=5),
    ]))
    occurrence = events.dao.get_occurrence(series.id, day)
    event = DomainEvent(event_type="service_plan.finalized", entity_id=occurrence.id)
    result = content.details(db, event, shared=True)
    for expected in ("Morning Service", "09:00", "Thanksgiving", "Opening prayer",
                     "Faith and hope", "Romans 5:1-5", "David", "Amazing Grace", "Key: G"):
        assert expected in result
    assert "PRIVATE NOTES" not in result
    monkeypatch.setattr(dispatch, "visible_to_recipient", lambda *_: False)
    assert content.recipient_details(db, 1, event) == result
    occurrence.plan_status = "draft"
    db.flush()
    assert not content.details(db, event, shared=True)
    assert content.recipient_details(db, 1, event) is None


def test_past_services_exclude_today_and_preserve_service_scope(monkeypatch):
    from unittest.mock import Mock
    from src.app.events.routers import event

    service, actor = Mock(), object()
    service.list_occurrences.return_value = ["older", "hidden", "recent"]
    visible = Mock(return_value=["older", "recent"])
    monkeypatch.setattr(event, "visible_occurrences", visible)
    monkeypatch.setattr(event.leading, "annotate", Mock())
    monkeypatch.setattr(event, "grant_scopes", lambda *_: {"assigned"})
    today = datetime.date.today()
    assert event.past_services(14, service, actor) == ["recent", "older"]
    service.list_occurrences.assert_called_once_with(
        today - datetime.timedelta(days=14), today - datetime.timedelta(days=1), None, None, True, True
    )
    visible.assert_called_once_with(service.dao.db, actor, service.list_occurrences.return_value, services_only=True)
    monkeypatch.setattr(event, "grant_scopes", lambda *_: set())
    with pytest.raises(event.HTTPException) as exc:
        event.past_services(14, service, actor)
    assert exc.value.status_code == 403
