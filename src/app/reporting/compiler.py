"""Compile bounded declarative predicates into SQLAlchemy bound expressions."""
from datetime import date, datetime, timezone
import math
from fastapi import HTTPException
from sqlalchemy import and_, or_, true
from .catalogue import OPS
from .schemas import Group, Relation
from src.app.people.models.database.models import Person


def invalid():
    raise HTTPException(422, "A report field, comparison or value is invalid or no longer available")


def typed(kind, value):
    if kind == "text" and isinstance(value, str) and len(value) <= 200:
        return value
    if kind == "boolean" and type(value) is bool:
        return value
    if kind == "number" and type(value) in (int, float) and abs(value) <= 1e12 and math.isfinite(value):
        return value
    if isinstance(value, str) and len(value) <= 32:
        try:
            if kind == "date":
                return date.fromisoformat(value)
            if kind == "datetime":
                stamp = datetime.fromisoformat(value)
                return stamp.astimezone(timezone.utc).replace(tzinfo=None) if stamp.tzinfo else stamp
        except ValueError:
            pass
    invalid()


def predicate(group, dataset):
    parts = []
    for child in group.children:
        if isinstance(child, Group):
            parts.append(predicate(child, dataset))
            continue
        if isinstance(child, Relation):
            relation = dataset.relations.get(child.relation)
            if relation is None:
                invalid()
            match = relation.query.where(predicate(child.where, relation)).correlate(Person).exists()
            parts.append(match if child.quantifier == "exists" else ~match)
            continue
        field = dataset.fields.get(child.field)
        if field is None or child.op not in field.operators():
            invalid()
        expr, op, value = field.expression, child.op, child.value
        if op in ("is_set", "not_set"):
            if value is not None:
                invalid()
            parts.append(expr.is_not(None) if op == "is_set" else expr.is_(None))
            continue
        if op in ("any_of","all_of","none_of"):
            if not isinstance(value,list) or not 1<=len(value)<=50 or field.array_contains is None:
                invalid()
            values=[typed("text",v) for v in value]
            if any(v not in dict(field.choices or ()) for v in values):
                invalid()
            checks=[field.array_contains(v) for v in values]
            comparison=or_(*checks) if op=="any_of" else and_(*checks) if op=="all_of" else ~or_(*checks)
            parts.append(and_(expr.is_not(None),comparison))
            continue
        if op == "in":
            if not isinstance(value, list) or not 1 <= len(value) <= 50:
                invalid()
            values=[typed(field.type,v) for v in value]
            if field.choices is not None and any(v not in dict(field.choices) for v in values):
                invalid()
            parts.append(expr.in_(values))
            continue
        v = typed(field.type, value)
        if field.choices is not None and v not in dict(field.choices):
            invalid()
        comparison = {"eq": lambda: expr == v, "ne": lambda: expr != v, "gt": lambda: expr > v,
                      "gte": lambda: expr >= v, "lt": lambda: expr < v, "lte": lambda: expr <= v,
                      "contains": lambda: expr.icontains(v, autoescape=True),
                      "starts_with": lambda: expr.istartswith(v, autoescape=True)}
        parts.append(comparison[op]())
    return (and_(*parts) if group.logic == "all" else or_(*parts)) if parts else true()


def compile_report(dataset, definition):
    if definition.group_by is not None and (definition.group_by not in dataset.fields or dataset.fields[definition.group_by].type=="multi"):
        invalid()
    if any(key not in dataset.fields for key in definition.columns) or any(
            item.field not in dataset.fields or dataset.fields[item.field].type=="multi" for item in definition.sort):
        invalid()
    columns = [dataset.fields[key].expression.label(key) for key in definition.columns]
    columns.append(dataset.identity.label("_row"))
    if dataset.link_id is not None:
        columns.append(dataset.link_id.label("_link"))
    order = []
    for item in definition.sort:
        expr = dataset.fields[item.field].expression
        order.append((expr.asc() if item.direction == "asc" else expr.desc()).nulls_last())
    return dataset.query.with_only_columns(*columns, maintain_column_froms=True).where(
        predicate(definition.filters, dataset)).order_by(*order, dataset.identity)
