from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field


class RuleInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_type: Annotated[str, Field(min_length=1, max_length=64)]
    scope_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    scope_role_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    target_kind: Literal["person", "group", "channel", "slack_dm", "slack_dm_group",
                         "email", "email_group", "telegram_dm", "telegram_dm_group",
                         "telegram_chat", "telegram_both"]
    template_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    target_id: Annotated[str, Field(min_length=1, max_length=32)]
    enabled: bool = True
    step_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    column_id: Annotated[int, Field(gt=0, le=2_147_483_647)] | None = None
    notify_actor: bool = True
