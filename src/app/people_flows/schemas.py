from datetime import date
from src.app.domain_events.rule_input import RuleInput
from typing import Annotated, Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints, model_validator

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Options(Input):
    flexible: bool = False
    repeat: bool = True
    corrections: bool = True
    notify_actor: bool = False


class Action(Input):
    kind: Literal["internal_notification"] = "internal_notification"
    enabled: bool = True
    targets: list[Annotated[str, Field(pattern=r"^(user|group):[1-9][0-9]{0,8}$")]] = Field(min_length=1, max_length=100)

    @model_validator(mode="after")
    def unique(self):
        if len(set(self.targets)) != len(self.targets):
            raise ValueError("Duplicate recipient")
        return self


Owner = Annotated[str, Field(pattern=r"^(user|group|role):[1-9][0-9]{0,8}$")]


class Assignment(Input):
    operation: Literal["assign"]
    command: UUID
    version: PositiveInt
    revision: PositiveInt
    assignee: Owner | None
    deadline: date | None


class Stage(Input):
    rules: list[RuleInput] = Field(default_factory=list, max_length=100)
    owner: Owner | None = None
    due_days: int | None = Field(None, ge=0, le=3650)
    id: int | None = None
    name: Name
    instructions: str = Field("", max_length=4000)
    actions: list[Action] = Field(default_factory=list, max_length=20)


class Definition(Input):
    name: Name
    description: str = Field("", max_length=2000)
    options: Options = Field(default_factory=Options)
    revision: int = 0
    steps: list[Stage] = Field(min_length=1, max_length=100)


class Enrol(Input):
    person: PositiveInt
    command: UUID
    revision: PositiveInt


class Move(Input):
    command: UUID
    version: PositiveInt
    revision: PositiveInt
    operation: Literal["advance", "complete", "withdraw", "correct_previous", "credit"]
    reason: str = Field("", max_length=500)
    credit: PositiveInt | None = None


class CommentInput(Input):
    share_slack: bool = False
    version: PositiveInt
    body: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]
