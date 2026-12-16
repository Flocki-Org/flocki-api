from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator


class VenueInput(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra="forbid")

    name: str = Field(min_length=1, max_length=120)
    address_source: Literal["church", "manual", "person"]
    address: str | None = Field(default=None, max_length=500)
    person_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def require_source(self):
        if self.address_source == "church" and (self.address is not None or self.person_id is not None):
            raise ValueError("Church-backed venues use the address in Church settings")
        if self.address_source == "manual" and (not self.address or self.person_id is not None):
            raise ValueError("Enter the address, without a linked person")
        if self.address_source == "person" and (self.person_id is None or self.address):
            raise ValueError("Choose a person without entering a separate address")
        return self


class VenueView(BaseModel):
    id: int
    has_image: bool = False
    name: str
    address_source: Literal["church", "online", "manual", "person"]
    address: str | None = None
    person_id: int | None = None
