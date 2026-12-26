"""Strict, declarative input; never accept SQL, arbitrary field names or functions."""
from __future__ import annotations
from typing import Annotated, Literal
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

Key = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.]{0,79}$")]
Operator = Literal["eq", "ne", "contains", "starts_with", "gt", "gte", "lt", "lte", "in", "is_set", "not_set", "any_of", "all_of", "none_of"]
Scalar = str | int | float | bool


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Condition(StrictModel):
    field: Key
    op: Operator
    value: Scalar | list[Scalar] | None = None


class Relation(StrictModel):
    relation: Literal["active_flow", "group_membership"]
    quantifier: Literal["exists", "none"] = "exists"
    where: Group


class Group(StrictModel):
    logic: Literal["all", "any"] = "all"
    children: list[Condition | Group | Relation] = Field(default_factory=list, max_length=30)


class Sort(StrictModel):
    field: Key
    direction: Literal["asc", "desc"] = "asc"


class AttendanceScope(StrictModel):
    series_id: int = Field(gt=0)
    days: int = Field(default=42, ge=1, le=365)
    min_meetings: int = Field(default=4, ge=1, le=52)
    consecutive: int = Field(default=3, ge=1, le=12)


class Definition(StrictModel):
    schema_version: Literal[1] = 1
    dataset: Literal["people", "flows", "tasks", "attendance", "meetings", "visitors"]
    attendance: AttendanceScope | None = None
    filters: Group = Field(default_factory=Group)
    columns: list[Key] = Field(min_length=1, max_length=20)
    sort: list[Sort] = Field(default_factory=list, max_length=3)
    group_by: Key | None = None

    @model_validator(mode="after")
    def complexity(self):
        if len(set(self.columns)) != len(self.columns) or len({s.field for s in self.sort}) != len(self.sort):
            raise ValueError("Duplicate columns or sort fields")
        relation_count = 0
        def visit(group, depth, inside_relation=False):
            nonlocal relation_count
            if depth > 3:
                raise ValueError("Maximum filter nesting is three levels")
            if not group.children and depth > 1:
                raise ValueError("Nested filter groups require a condition")
            total = 0
            for child in group.children:
                if isinstance(child, Group):
                    total += visit(child, depth + 1, inside_relation)
                elif isinstance(child, Relation):
                    if inside_relation:
                        raise ValueError("Related conditions cannot contain another relationship")
                    relation_count += 1
                    total += visit(child.where, depth + 1, True)
                else:
                    total += 1
            return total
        if visit(self.filters, 1) > 30 or relation_count > 3:
            raise ValueError("Maximum 30 conditions and 3 related scopes")
        return self


class RunInput(StrictModel):
    definition: Definition
    offset: int = Field(default=0, ge=0, le=10000)
    run_token: str | None = Field(default=None, max_length=1024)
    limit: int = Field(default=50, ge=1, le=200)


class SaveInput(StrictModel):
    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]
    description: Annotated[str, StringConstraints(max_length=500)] = ""
    definition: Definition
    favourite: bool = False
    revision: int | None = Field(default=None, ge=1)
