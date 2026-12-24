import datetime
from typing import List, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.app.events.plan_layout import validate_plan_layout

from src.app.people.models.people import ViewAddress
from src.app.venues.types import VenueView

PLAN_ITEM_TYPES = ("song", "reading", "call_to_worship_reading", "corporate_reading", "sermon", "prayer", "communion", "offering", "notices", "baptism", "ministry_slot", "testimony", "custom")
PlanItemType = Literal["song", "reading", "call_to_worship_reading", "corporate_reading", "sermon", "prayer", "communion", "offering", "notices", "baptism", "ministry_slot", "testimony", "custom"]
EditScope = Literal["this", "following", "all"]
VenueMode = Literal["fixed", "rotating"]


class EventTypeInput(BaseModel):
    name: str
    description: Optional[str] = None
    colour: Optional[str] = None
    has_order_of_service: bool = False
    tracks_attendance: bool = False
    default_location: Literal["church", "address"] = "address"
    display_order: int = 0
    active: bool = True
    ministry_ids: Optional[List[int]] = Field(None, max_length=200)

    model_config = ConfigDict(json_schema_extra={"example": {
        "name": "Youth service", "colour": "#7C3AED", "has_order_of_service": True,
        "tracks_attendance": True, "default_location": "church",
    }})


class EventTypeUpdate(BaseModel):
    name: Optional[str] = None
    description: Optional[str] = None
    colour: Optional[str] = None
    has_order_of_service: Optional[bool] = None
    tracks_attendance: Optional[bool] = None
    default_location: Optional[Literal["church", "address"]] = None
    display_order: Optional[int] = None
    active: Optional[bool] = None
    ministry_ids: Optional[List[int]] = Field(None, max_length=200)


class EventTypeView(BaseModel):
    id: int
    name: str
    description: Optional[str] = None
    colour: Optional[str] = None
    has_order_of_service: bool = False
    tracks_attendance: bool = False
    default_location: str = "address"
    display_order: int = 0
    active: bool = True


class LinkedMinistry(BaseModel):
    id: int
    name: str


class EventTypeDetail(EventTypeView):
    ministry_ids: List[int] = Field(default_factory=list)
    ministries: List[LinkedMinistry] = Field(default_factory=list)
    default_ministry_keys: List[str] = Field(default_factory=list,
        description="Ministry types this preloaded event type links to by default")


class RecurrenceInput(BaseModel):
    frequency: Literal["weekly", "monthly", "yearly"]
    interval: int = Field(1, ge=1, le=52)
    weekdays: List[Literal["MO", "TU", "WE", "TH", "FR", "SA", "SU"]] = Field(default_factory=list)
    positions: List[int] = Field(default_factory=list, description="Week of the month: 1 to 5, or -1 for the last")
    until: Optional[datetime.date] = None


class RecurrenceView(RecurrenceInput):
    label: str


class LocationInput(BaseModel):
    use_church_address: bool = False
    address_id: Optional[int] = None
    venue: Optional[str] = None
    online_url: Optional[str] = None


class LocationView(BaseModel):
    use_church_address: bool = False
    address: Optional[ViewAddress] = None
    venue: Optional[str] = None
    online_url: Optional[str] = None


class CreateEvent(BaseModel):
    excluded_venue_ids: list[int] = Field(default_factory=list, max_length=102)
    event_type_id: int
    title: str
    description: Optional[str] = None
    group_id: Optional[int] = None
    start_date: datetime.date
    start_time: Optional[datetime.time] = None
    end_time: Optional[datetime.time] = None
    all_day: bool = False
    attendance_mode: Literal["off", "group", "names", "room", "both"] | None = None
    website_public: bool = False
    website_immediate: bool = False
    website_details: Optional[str] = Field(None, max_length=10000)
    venue_id: int | None = Field(None, ge=-1)
    venue_mode: VenueMode = "fixed"
    location: Optional[LocationInput] = None
    recurrence: Optional[RecurrenceInput] = None

    @model_validator(mode="after")
    def check_times(self):
        if self.start_time and self.end_time and self.end_time <= self.start_time:
            raise ValueError("End time must be after the start time")
        return self

    model_config = ConfigDict(json_schema_extra={"example": {
        "event_type_id": 1,
        "title": "Sunday Morning Service",
        "start_date": "2026-11-22",
        "start_time": "09:00:00",
        "end_time": "10:30:00",
        "location": {"use_church_address": True},
        "recurrence": {"frequency": "weekly", "weekdays": ["SU"]},
    }})


class RotationChange(BaseModel):
    effective_date: datetime.date
    venue_id: int
    included: bool


class UpdateEventSeries(BaseModel):
    excluded_venue_ids: list[int] = Field(default_factory=list, max_length=102)
    rotation_changes: list[RotationChange] = Field(default_factory=list, max_length=102)

    event_type_id: Optional[int] = None
    title: Optional[str] = None
    description: Optional[str] = None
    group_id: Optional[int] = None
    start_date: Optional[datetime.date] = None
    start_time: Optional[datetime.time] = None
    end_time: Optional[datetime.time] = None
    all_day: Optional[bool] = None
    attendance_mode: Literal["off", "group", "names", "room", "both"] | None = None
    website_public: Optional[bool] = None
    website_immediate: Optional[bool] = None
    website_details: Optional[str] = Field(None, max_length=10000)
    venue_id: int | None = Field(None, ge=-1)
    venue_mode: VenueMode | None = None
    location: Optional[LocationInput] = None
    recurrence: Optional[RecurrenceInput] = None


class UpdateOccurrence(BaseModel):
    excluded_venue_ids: list[int] = Field(default_factory=list, max_length=102)
    """Edit one date of a series. `scope` decides how far the change reaches."""

    scope: EditScope = "this"
    title: Optional[str] = None
    description: Optional[str] = None
    date: Optional[datetime.date] = Field(None, description="Move this occurrence to another date (scope 'this' only)")
    start_time: Optional[datetime.time] = None
    end_time: Optional[datetime.time] = None
    all_day: Optional[bool] = None
    attendance_mode: Literal["off", "group", "names", "room", "both"] | None = None
    website_public: Optional[bool] = None
    website_immediate: Optional[bool] = None
    website_details: Optional[str] = Field(None, max_length=10000)
    venue_id: int | None = Field(None, ge=-1)
    venue_mode: VenueMode | None = None
    location: Optional[LocationInput] = None
    event_type_id: Optional[int] = None
    group_id: Optional[int] = None
    recurrence: Optional[RecurrenceInput] = None

    model_config = ConfigDict(json_schema_extra={"example": {"scope": "this", "title": "Easter Sunday"}})


class CancelOccurrence(BaseModel):
    reason: Optional[str] = None


class CancelRange(BaseModel):
    start: datetime.date
    end: datetime.date
    reason: Optional[str] = None

    @model_validator(mode="after")
    def check_range(self):
        if self.end < self.start:
            raise ValueError("End must be on or after start")
        return self


class DuplicateEvent(BaseModel):
    date: datetime.date
    start_time: Optional[datetime.time] = None
    end_time: Optional[datetime.time] = None
    title: Optional[str] = None


class SeriesView(BaseModel):
    rotation_changes: list[RotationChange] = Field(default_factory=list)
    id: int
    title: str
    description: Optional[str] = None
    event_type: EventTypeView
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    image_id: Optional[int] = None
    venue_id: int | None = None
    venue: VenueView | None = None
    venue_mode: VenueMode = "fixed"
    possible_venues: list[VenueView] = Field(default_factory=list)
    location: LocationView
    start_date: datetime.date
    start_time: Optional[datetime.time] = None
    end_time: Optional[datetime.time] = None
    all_day: bool = False
    attendance_mode: Literal["off", "group", "names", "room", "both"] | None = None
    website_public: bool = False
    website_immediate: bool = False
    website_details: Optional[str] = Field(None, max_length=10000)
    recurrence: Optional[RecurrenceView] = None
    schedule_label: str
    next_date: Optional[datetime.date] = None
    status: str


class CreatedSeriesView(SeriesView):
    first_occurrence_date: datetime.date | None = Field(
        description="First scheduled date from the series start, or null if the rule yields no dates.",
    )


class OccurrenceView(BaseModel):
    leader_enabled: bool = False
    leader_name: Optional[str] = None
    leader_reply: Optional[str] = None
    leader_response_expected: Optional[bool] = None
    venue_override: bool = False
    key: str = Field(description="Stable reference: '<series_id>:<original_date>'")
    id: Optional[int] = Field(None, description="Set once the occurrence has been saved")
    series_id: int
    original_date: datetime.date
    date: datetime.date
    start_time: Optional[datetime.time] = None
    end_time: Optional[datetime.time] = None
    all_day: bool = False
    attendance_mode: Literal["off", "group", "names", "room", "both"] | None = None
    website_public: bool = False
    website_immediate: bool = False
    website_details: Optional[str] = Field(None, max_length=10000)
    title: str
    description: Optional[str] = None
    event_type: EventTypeView
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    image_id: Optional[int] = None
    venue_id: int | None = None
    venue: VenueView | None = None
    venue_mode: VenueMode = "fixed"
    possible_venues: list[VenueView] = Field(default_factory=list)
    location: LocationView
    is_recurring: bool
    schedule_label: str
    status: str
    cancel_reason: Optional[str] = None
    overridden_fields: List[str] = Field(default_factory=list)
    plan_state: Optional[Literal["not_started", "draft", "final"]] = None
    plan_item_count: int = 0
    roster_duty_count: int = 0


class PlanItemInput(BaseModel):
    sermon_id: Optional[int] = Field(None, gt=0)
    sermon_revision: Optional[int] = Field(None, gt=0)
    item_type: PlanItemType
    title: Optional[str] = None
    song_id: Optional[int] = None
    song_key: Optional[str] = None
    scripture_reference: Optional[str] = None
    person_id: Optional[int] = None
    person_name: Optional[str] = None
    assigned_group_id: Optional[int] = Field(None, gt=0)
    skip_worship_team_default: bool = False
    skip_leader_default: bool = False
    duration_minutes: Optional[int] = Field(None, ge=0, le=600)
    notes: Optional[str] = None
    leader_cue: Optional[str] = Field(None, max_length=300)
    section_id: Optional[str] = Field(None, min_length=1, max_length=80)
    section_title: Optional[str] = Field(None, min_length=1, max_length=80)
    timing_key: Optional[str] = Field(None, min_length=1, max_length=80)
    during_item_key: Optional[str] = Field(None, min_length=1, max_length=80)

    @model_validator(mode="after")
    def strip_section_title(self):
        if self.section_title is not None:
            self.section_title = self.section_title.strip()
            if not self.section_title:
                raise ValueError("Enter a section heading")
        return self

    def is_unfilled_song(self) -> bool:
        return self.item_type == "song" and not self.song_id and not (self.title or "").strip()

class ServiceItemAssignee(BaseModel):
    person_id: Optional[int] = Field(None, gt=0)
    person_name: Optional[str] = None
    group_id: Optional[int] = Field(None, gt=0)


class AssignmentResponse(BaseModel):
    status: Literal["confirmed", "issue", "question"]
    note: Optional[str] = Field(None, max_length=500)
    assignee: ServiceItemAssignee


class OccurrencePlanItemInput(PlanItemInput):
    roster_assignment_id: Optional[int] = Field(None, gt=0)
    assignment_response: Optional[AssignmentResponse] = None

    @model_validator(mode="before")
    @classmethod
    def accept_common_plan_item(cls, value):
        if isinstance(value, PlanItemInput) and not isinstance(value, OccurrencePlanItemInput):
            return value.model_dump(exclude_unset=True)
        return value


class PlanItemView(OccurrencePlanItemInput):
    effective_group_id: Optional[int] = None
    effective_group_name: Optional[str] = None
    assigned_group_name: Optional[str] = None
    sermon_series_name: Optional[str] = None
    sermon_youtube_url: Optional[str] = None
    id: int
    position: int
    song_name: Optional[str] = None
    song_ccli_number: Optional[str] = None
    song_default_key: Optional[str] = None
    person_display_name: Optional[str] = None
    planned_start: Optional[datetime.time] = None


class TemplateInput(BaseModel):
    items: List[PlanItemInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def valid_layout(self):
        validate_plan_layout(self.items)
        return self


class NamedTemplateInput(TemplateInput):
    name: str = Field(min_length=1, max_length=120)

    @model_validator(mode="after")
    def validate_name(self):
        self.name = self.name.strip()
        if not self.name:
            raise ValueError("Enter a template name")
        return self


class NamedTemplateSummary(BaseModel):
    id: int
    name: str
    item_count: int


class NamedTemplateItem(PlanItemInput):
    assigned_group_name: Optional[str] = None
    song_name: Optional[str] = None
    person_display_name: Optional[str] = None


class NamedTemplateView(NamedTemplateSummary):
    items: List[NamedTemplateItem]


class PreachingRosterVersion(BaseModel):
    assignment_id: int = Field(gt=0)
    revision: int = Field(gt=0)


class RosteredPreacher(PreachingRosterVersion):
    person_id: int
    name: str


class PlanInput(BaseModel):
    preaching_roster_version: Optional[PreachingRosterVersion] = None
    service_theme: Optional[str] = Field(None, max_length=120)
    worship_team_group_id: Optional[int] = Field(None, gt=0)
    status: Literal["draft", "final"] = "draft"
    items: List[OccurrencePlanItemInput] = Field(default_factory=list)

    @model_validator(mode="after")
    def final_songs_need_selection(self):
        validate_plan_layout(self.items)
        if self.status == "final":
            missing = [str(i) for i, item in enumerate(self.items, start=1) if item.is_unfilled_song()]
            if missing:
                raise ValueError(f"Choose a library song or enter a title for song rows {', '.join(missing)} before marking the plan final")
        return self

    model_config = ConfigDict(json_schema_extra={"example": {
        "status": "draft",
        "items": [
            {"item_type": "song", "song_id": 1, "song_key": "G", "duration_minutes": 4},
            {"item_type": "reading", "scripture_reference": "John 1:1-14", "person_name": "Guest reader", "duration_minutes": 3},
            {"item_type": "sermon", "title": "The Word became flesh", "scripture_reference": "John 1:14", "person_id": 1, "duration_minutes": 30},
        ],
    }})



class ServiceLeaderPerson(BaseModel):
    id: int
    name: str


class ServiceLeaderRoster(BaseModel):
    group_id: Optional[int] = None
    group_name: Optional[str] = None
    members: List[ServiceLeaderPerson] = Field(default_factory=list)


class ServiceLeaderAssignment(BaseModel):
    slot_id: Optional[int] = None
    revision: Optional[int] = None
    person_id: Optional[int] = Field(..., gt=0)

class RosterDutyView(BaseModel):
    id: int
    label: str
    note: Optional[str] = None
    ministry: str
    person_id: Optional[int] = None
    person_name: str
    plan_item_kind: Optional[str] = None
    response_expected: Optional[bool] = None
    response: Optional[str] = None


class WorshipTeamOption(BaseModel):
    id: int
    name: str


class CoverageDuty(BaseModel):
    label: str
    names: List[str] = Field(default_factory=list)
    assigned: int
    confirmed: int
    optional: int
    needed: int
    needs_cover: bool


class CoverageView(BaseModel):
    ministry_id: int
    ministry_key: Optional[str] = None
    name: str
    state: Literal["unassigned", "cover", "rostered", "not_required"]
    requested: bool = False
    duties: List[CoverageDuty] = Field(default_factory=list)
    can_request: bool = False
    can_open_roster: bool = False


class PlanView(BaseModel):
    roster_coverage: List[CoverageView] = Field(default_factory=list)
    leading_ministry_id: Optional[int] = None
    leading_roster: bool = False
    leader_reply: Optional[str] = None
    leader_response_expected: Optional[bool] = None
    leader_review: bool = False
    final_leader_name: Optional[str] = None
    leader_slot_id: Optional[int] = None
    leader_revision: Optional[int] = None
    can_assign_leader: bool = False
    rostered_preacher: Optional[RosteredPreacher] = None
    roster_duties: List[RosterDutyView] = Field(default_factory=list)
    can_edit: bool = False
    can_edit_songs: bool = False
    can_finalise: bool = False
    can_delete: bool = False
    editable_song_group_ids: List[int] = Field(default_factory=list)
    service_theme: Optional[str] = None
    worship_team_group_id: Optional[int] = None
    worship_team_group_name: Optional[str] = None
    effective_worship_team_group_id: Optional[int] = None
    effective_worship_team_group_name: Optional[str] = None
    worship_team_options: List[WorshipTeamOption] = Field(default_factory=list)
    rostered_worship_team: Optional[WorshipTeamOption] = None
    occurrence: OccurrenceView
    initialised: bool
    service_leader: Optional[ServiceLeaderPerson] = None
    status: Literal["draft", "final"]
    total_minutes: int
    items: List[PlanItemView]


class SongUsageView(BaseModel):
    song_id: int
    name: Optional[str] = None
    code: Optional[str] = None
    ccli_number: Optional[str] = None
    times_used: int
    last_used: Optional[datetime.date] = None


class SongUsageSummary(BaseModel):
    song_id: int
    last_used: Optional[datetime.date] = None
    times_used_last_3_months: int
    next_scheduled: Optional[datetime.date] = None


class SongHistoryEntry(BaseModel):
    date: datetime.date
    series_id: int
    title: str
    song_key: Optional[str] = None
    cancelled: bool = False


class SongUsageDetail(BaseModel):
    song_id: int
    times_used_last_12_months: int
    last_used: Optional[datetime.date] = None
    next_scheduled: Optional[datetime.date] = None
    history: List[SongHistoryEntry]
