from typing import Any, List, Optional, Literal

from pydantic import BaseModel, ConfigDict, Field


class CustomFieldOptionInput(BaseModel):
    value: str
    label: Optional[str] = None
    display_order: int = 0
    active: bool = True


class CustomFieldOptionView(CustomFieldOptionInput):
    id: int


class CreateCustomField(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: Optional[str] = None
    field_type: str
    required: bool = False
    active: bool = True
    display_order: int = 0
    default_value: Optional[str] = None
    entity_type: str = "person"
    tab_id: Optional[int] = Field(default=None, gt=0)
    self_service: Literal["hidden", "read_only", "fill_once", "editable"] = "hidden"
    options: List[CustomFieldOptionInput] = Field(default_factory=list, max_length=100)

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "name": "Shirt size",
                "description": "Used for retreat planning",
                "field_type": "single_select",
                "entity_type": "person",
                "options": [
                    {"value": "S", "label": "Small"},
                    {"value": "M", "label": "Medium"},
                    {"value": "L", "label": "Large"},
                ],
            }
        }
    )


class UpdateCustomField(BaseModel):
    tab_id: Optional[int] = Field(default=None, gt=0)
    self_service: Optional[Literal["hidden", "read_only", "fill_once", "editable"]] = None
    expected_revision: Optional[int] = Field(default=None, gt=0)
    name: Optional[str] = None
    description: Optional[str] = None
    field_type: Optional[str] = None
    required: Optional[bool] = None
    active: Optional[bool] = None
    display_order: Optional[int] = None
    default_value: Optional[str] = None
    entity_type: Optional[str] = None
    options: Optional[List[CustomFieldOptionInput]] = Field(default=None, max_length=100)


class CustomFieldDefinitionView(BaseModel):
    id: int
    tab_id: Optional[int] = None
    self_service: str = "hidden"
    revision: int = 1
    name: str
    description: Optional[str] = None
    field_type: str
    required: bool = False
    active: bool = True
    display_order: int = 0
    default_value: Optional[str] = None
    entity_type: str
    options: List[CustomFieldOptionView] = Field(default_factory=list)

    model_config = ConfigDict(from_attributes=True)


class CustomFieldValueInput(BaseModel):
    field_id: int
    value: Any = None


class CustomFieldValueView(BaseModel):
    field_id: int
    name: str
    field_type: str
    value: Any = None


class TabInput(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    display_order: int = Field(default=0, ge=0, le=10000)
    active: bool = True
    sensitive: bool = True
    reader_role_ids: list[int] = Field(default_factory=list, max_length=100)
    editor_role_ids: list[int] = Field(default_factory=list, max_length=100)
    expected_revision: Optional[int] = Field(default=None, gt=0)


class TabView(TabInput):
    id: int
    revision: int
    model_config = ConfigDict(from_attributes=True)


class AnswerPatch(BaseModel):
    changes: list[CustomFieldValueInput] = Field(max_length=200)
    revision: str = Field(pattern=r"^[a-f0-9]{64}$")
