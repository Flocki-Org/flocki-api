"""Default selected running-order items to the rostered service leader."""

LEADER_ITEM_TYPES = frozenset({"reading", "prayer", "notices", "communion", "offering"})
LEADER_ITEM_TITLES = frozenset({"call to worship"})


def _title(item):
    return " ".join((getattr(item, "title", None) or "").split()).casefold()


def defaults_to_service_leader(item):
    item_type = getattr(item, "item_type", None)
    if item_type == "corporate_reading":
        return False
    if item_type in LEADER_ITEM_TYPES:
        return True
    return _title(item) in LEADER_ITEM_TITLES


def item_unassigned(item):
    person_name = (getattr(item, "person_name", None) or "").strip()
    return not getattr(item, "person_id", None) and not person_name and not getattr(item, "assigned_group_id", None)


def apply_service_leader_defaults(items, leader_id, *, person_name=None):
    """Assign the leader to matching items that are not already set to someone."""
    if not leader_id:
        return False
    changed = False
    for item in items:
        if getattr(item, "skip_leader_default", False):
            continue
        if not defaults_to_service_leader(item) or not item_unassigned(item):
            continue
        item.person_id = leader_id
        item.person_name = None
        if hasattr(item, "person_display_name"):
            item.person_display_name = person_name
        changed = True
    return changed
