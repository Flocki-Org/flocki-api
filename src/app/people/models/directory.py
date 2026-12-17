from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel
from sqlalchemy import Column, ForeignKey, Integer, String, UniqueConstraint

from src.app.database import Base
from src.app.database_types import portable_json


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

    @model_validator(mode="after")
    def validate_age_order(self):
        if self.age_min is not None and self.age_max is not None and self.age_min > self.age_max:
            raise ValueError("Minimum age cannot exceed maximum age")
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
