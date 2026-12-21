import datetime
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint

from src.app.database import Base
from src.app.database_types import portable_json
from src.app.people.models.search import DATE_RANGES


DirectoryColumn = Literal[
    "firstName", "lastName", "preferredName", "lifecycleStatus", "membershipStatus",
    "email", "mobileNumber", "registeredDate", "categories",
]
DIRECTORY_COLUMNS = get_args(DirectoryColumn)
DEFAULT_COLUMNS: tuple[DirectoryColumn, ...] = (
    "firstName", "lastName", "lifecycleStatus", "email", "mobileNumber", "registeredDate",
)
SearchText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=180)]
ViewName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
RecordId = Annotated[int, Field(gt=0)]
Age = Annotated[int, Field(ge=0, le=150)]
Month = Annotated[int, Field(ge=1, le=12)]
FieldBound = Annotated[str, StringConstraints(strip_whitespace=True, max_length=40)]


class DirectoryFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)

    phone: SearchText | None = None
    membership_status: SearchText | None = None
    category_id: RecordId | None = None
    group_id: RecordId | None = None
    department_id: RecordId | None = None
    age_min: Age | None = None
    age_max: Age | None = None
    birthday_month: Month | None = None
    household_id: RecordId | None = None
    gender: SearchText | None = None
    marital_status: SearchText | None = None
    baptism_status: SearchText | None = None
    baptism_date_from: datetime.date | None = None
    baptism_date_to: datetime.date | None = None
    member_since_from: datetime.date | None = None
    member_since_to: datetime.date | None = None
    date_first_attended_from: datetime.date | None = None
    date_first_attended_to: datetime.date | None = None
    registered_date_from: datetime.date | None = None
    registered_date_to: datetime.date | None = None
    date_joined_from: datetime.date | None = None
    date_joined_to: datetime.date | None = None
    volunteer_status: SearchText | None = None
    service_type_id: RecordId | None = None
    school_grade: SearchText | None = None
    preferred_language: SearchText | None = None
    nationality: SearchText | None = None
    custom_field_id: RecordId | None = None
    custom_field_value: SearchText | None = None
    custom_field_min: FieldBound | None = None
    custom_field_max: FieldBound | None = None

    @model_validator(mode="after")
    def validate_age_order(self):
        if self.age_min is not None and self.age_max is not None and self.age_min > self.age_max:
            raise ValueError("Minimum age cannot exceed maximum age")
        for name in DATE_RANGES:
            start, end = getattr(self, f"{name}_from"), getattr(self, f"{name}_to")
            if start and end and start > end:
                raise ValueError(f"The {name.replace('_', ' ')} range ends before it starts")
        return self


class DirectorySettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    search: SearchText = ""
    status: Literal["", "visitor", "regular_attender", "member", "inactive", "archived", "deceased"] = ""
    filters: DirectoryFilters = Field(default_factory=DirectoryFilters)
    columns: list[DirectoryColumn] = Field(default_factory=lambda: list(DEFAULT_COLUMNS), min_length=1, max_length=9)

    @model_validator(mode="after")
    def validate_columns(self):
        if len(self.columns) != len(set(self.columns)):
            raise ValueError("Columns cannot be repeated")
        return self


class DirectoryViewInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: ViewName
    settings: DirectorySettings


class DirectoryView(DirectoryViewInput):
    model_config = ConfigDict(from_attributes=True)

    id: int


class SavedPeopleView(Base):
    __tablename__ = "saved_people_views"
    __table_args__ = (UniqueConstraint("user_id", "name_key"),)

    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    name = Column(String(80), nullable=False)
    name_key = Column(String(240), nullable=False)
    settings = Column(portable_json(), nullable=False)
