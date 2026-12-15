"""Validate running-order structure independently of who is assigned to a row."""


def validate_plan_layout(items):
    section = None
    sections = {}
    timing_keys = set()
    parent = None
    for item in items:
        if bool(item.section_id) != bool(item.section_title):
            raise ValueError("A section needs an ID and a heading")
        if item.section_id:
            if item.section_id in sections and (
                item.section_id != section or sections[item.section_id] != item.section_title
            ):
                raise ValueError("A section must be one continuous group with one heading")
            sections[item.section_id] = item.section_title
        section = item.section_id
        if item.timing_key:
            if item.timing_key in timing_keys:
                raise ValueError("Each simultaneous item needs a unique timing key")
            timing_keys.add(item.timing_key)
        if item.during_item_key:
            if item.item_type != "song" or item.timing_key or not parent or parent.item_type == "song" \
                or parent.timing_key != item.during_item_key or parent.section_id != item.section_id:
                raise ValueError("A song that runs during another item must stay directly below that item")
        else:
            parent = item


def scheduled_minutes(item):
    return 0 if item.during_item_key else (item.duration_minutes or 0)
