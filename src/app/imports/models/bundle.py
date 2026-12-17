from typing import Any, Optional

from pydantic import AliasChoices, BaseModel, ConfigDict, Field


from src.app.people.models.people import Gender


class ImportRecord(BaseModel):
    external_id: str
    model_config = ConfigDict(extra="allow")


class ImportPerson(ImportRecord):
    external_id: str = Field(validation_alias=AliasChoices("external_id", "id"))
    first_name: Optional[str] = Field(None, validation_alias=AliasChoices("first_name", "firstname"))
    last_name: Optional[str] = Field(None, validation_alias=AliasChoices("last_name", "lastname"))
    preferred_name: Optional[str] = None
    middle_name: Optional[str] = None
    title: Optional[str] = None
    email: Optional[str] = None
    mobile_number: Optional[str] = Field(None, validation_alias=AliasChoices("mobile_number", "mobile"))
    phone: Optional[str] = None
    gender: Optional[Gender] = None
    marital_status: Optional[str] = None
    date_of_birth: Optional[str] = Field(None, validation_alias=AliasChoices("date_of_birth", "birthday"))
    marriage_date: Optional[str] = Field(None, validation_alias=AliasChoices("marriage_date", "anniversary"))
    lifecycle_status: Optional[str] = None
    membership_status: Optional[str] = None
    external_image_url: Optional[str] = Field(None, validation_alias=AliasChoices("external_image_url", "picture"))
    category_external_id: Optional[str] = Field(None, validation_alias=AliasChoices("category_external_id", "category_id"))
    family_id: Optional[str] = Field(None, coerce_numbers_to_str=True)
    family_relationship: Optional[str] = None
    contact: Optional[bool] = None
    volunteer: Optional[bool] = None
    archived: Optional[bool] = None
    status: Optional[str] = None
    suspended: Optional[bool] = None
    admin: Optional[bool] = None
    home_address: Optional[str] = None
    home_address2: Optional[str] = None
    home_city: Optional[str] = None
    home_state: Optional[str] = None
    home_postcode: Optional[str] = None
    home_country: Optional[str] = None
    mailing_address: Optional[str] = None
    mailing_address2: Optional[str] = None
    mailing_city: Optional[str] = None
    mailing_state: Optional[str] = None
    mailing_postcode: Optional[str] = None
    mailing_country: Optional[str] = None
    date_added: Optional[str] = None

    def address_parts(self, prefix: str) -> dict:
        return {
            field: value
            for field in ("address", "address2", "city", "state", "postcode", "country")
            if (value := getattr(self, f"{prefix}_{field}", None))
        }


class ImportHousehold(ImportRecord):
    name: Optional[str] = None
    notes: Optional[str] = None
    leader_external_id: str
    member_external_ids: list[str] = Field(default_factory=list)
    address: Optional[dict] = None


class ImportGroup(ImportRecord):
    name: str
    description: Optional[str] = None
    category_external_id: Optional[str] = None
    status: str = "active"
    # Kept on the external reference only; a group's schedule lives on its event series.
    meeting_day: Optional[str] = None
    meeting_frequency: Optional[str] = None
    meeting_location: Optional[str] = None


class ImportMembership(BaseModel):
    group_external_id: str
    person_external_id: str
    role_name: Optional[str] = "Member"
    status: str = "active"
    model_config = ConfigDict(extra="allow")


class ImportCategory(ImportRecord):
    external_id: str = Field(validation_alias=AliasChoices("external_id", "id"))
    name: str
    description: Optional[str] = None
    colour: Optional[str] = None
    kind: str = "person"


class ImportCustomField(ImportRecord):
    name: str
    field_type: str
    entity_type: str = "person"
    description: Optional[str] = None
    required: bool = False
    options: list[str] = Field(default_factory=list)


class ImportCustomFieldValue(BaseModel):
    person_external_id: str
    field_external_id: str
    value: Any = None
    model_config = ConfigDict(extra="allow")


class ImportBundle(BaseModel):
    source: str = "elvanto"
    people: list[ImportPerson] = Field(default_factory=list)
    households: list[ImportHousehold] = Field(default_factory=list)
    groups: list[ImportGroup] = Field(default_factory=list)
    memberships: list[ImportMembership] = Field(default_factory=list)
    categories: list[ImportCategory] = Field(default_factory=list)
    custom_fields: list[ImportCustomField] = Field(default_factory=list)
    custom_field_values: list[ImportCustomFieldValue] = Field(default_factory=list)

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "source": "elvanto",
                "people": [{"external_id": "p-1", "first_name": "Ada", "last_name": "Lovelace", "email": "ada@example.com"}],
                "groups": [{"external_id": "g-1", "name": "Bible study"}],
                "memberships": [{"group_external_id": "g-1", "person_external_id": "p-1", "role_name": "Leader"}],
            }
        }
    )
