"""Identify and migrate Call to Worship scripture readings."""

CALL_TO_WORSHIP_READING = "call_to_worship_reading"
LEGACY_CALL_TO_WORSHIP_TYPES = frozenset({"reading", "custom"})


def normalised_title(title):
    return " ".join((title or "").split()).casefold()


def is_legacy_call_to_worship_reading(item_type, title):
    return item_type in LEGACY_CALL_TO_WORSHIP_TYPES and normalised_title(title) == "call to worship"


def migrate_call_to_worship_readings(connection):
    """Turn stored Call to Worship readings into the dedicated item type."""
    from sqlalchemy import inspect, text

    tables = set(inspect(connection).get_table_names())
    if "service_plan_items" in tables:
        rows = connection.execute(text("SELECT id, item_type, title FROM service_plan_items")).mappings()
        for row in rows:
            if is_legacy_call_to_worship_reading(row["item_type"], row["title"]):
                connection.execute(
                    text("UPDATE service_plan_items SET item_type = :item_type WHERE id = :id"),
                    {"item_type": CALL_TO_WORSHIP_READING, "id": row["id"]},
                )
    if "named_service_templates" in tables:
        templates = connection.execute(text("SELECT id, items FROM named_service_templates")).mappings()
        for row in templates:
            items = _template_items(row["items"])
            changed = False
            for item in items:
                if isinstance(item, dict) and is_legacy_call_to_worship_reading(item.get("item_type"), item.get("title")):
                    item["item_type"] = CALL_TO_WORSHIP_READING
                    changed = True
            if changed:
                connection.execute(
                    text("UPDATE named_service_templates SET items = :items WHERE id = :id"),
                    {"items": _dump_template_items(items), "id": row["id"]},
                )


def _template_items(value):
    import json

    if isinstance(value, list):
        return [dict(item) if isinstance(item, dict) else item for item in value]
    if isinstance(value, str) and value.strip():
        parsed = json.loads(value)
        return parsed if isinstance(parsed, list) else []
    return []


def _dump_template_items(items):
    import json

    return json.dumps(items)
