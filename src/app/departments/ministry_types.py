"""Stable ministry identities. Only the upgrade reads historical display names."""
import hashlib
import re
import unicodedata

from sqlalchemy import text

CORPORATE_READING = "corporate-bible-reading"
BIBLE_STUDY = "bible-study"
WORSHIP = "worship"
PREACHING = "preaching"
SERVICE_LEADING = "service-leading"
BUILTIN_TYPES = {
    SERVICE_LEADING: "Service Leading",
    CORPORATE_READING: "Corporate Bible Reading",
    PREACHING: "Preaching",
    WORSHIP: "Worship",
    "hospitality": "Hospitality",
    BIBLE_STUDY: "Bible Study",
    "ushers": "Ushers",
    "childrens-ministry": "Children’s Ministry",
    "youth": "Youth",
    "prayer": "Prayer",
    "outreach": "Outreach",
}


def shown_in_main_menu(ministry):
    return ministry.show_in_main_menu is True or (
        ministry.show_in_main_menu is None and ministry.ministry_key in (WORSHIP, SERVICE_LEADING)
    )


def clean_label(label):
    return " ".join(unicodedata.normalize("NFKC", label).split())


def custom_key(label):
    return "custom:" + hashlib.sha256(clean_label(label).casefold().encode()).hexdigest()


def legacy_ministry_type(name):
    name = clean_label(name).casefold()
    if re.fullmatch(r"(?:corporate )?(?:bible|scripture) read(?:ing|ers?)(?: ministry)?", name):
        return CORPORATE_READING
    aliases = {
        "bible study ministry": BIBLE_STUDY,
        "worship ministry": WORSHIP, "worship team": WORSHIP, "worship team ministry": WORSHIP,
        "preachers": "preaching", "preaching ministry": "preaching",
        "hospitality ministry": "hospitality", "hospitality team": "hospitality",
        "ushering": "ushers", "ushers ministry": "ushers",
    }
    return aliases.get(name) or next((key for key, label in BUILTIN_TYPES.items() if label.casefold() == name), None)


def backfill_ministry_types(connection):
    rows = connection.execute(text(
        "SELECT id, name, ministry_key, show_in_main_menu, active FROM ministries ORDER BY id"
    )).mappings().all()
    assignments = connection.execute(text(
        "SELECT DISTINCT department_id, plan_item_kind FROM ministry_duty_assignments"
    )).all()
    duty_ids = {department_id for department_id, _ in assignments}
    reader_ids = {department_id for department_id, kind in assignments if kind == "reading"}
    worship_ids = set(connection.execute(text(
        "SELECT DISTINCT g.department_id FROM groups g "
        "JOIN ministry_roster_settings s ON g.id = s.group_id WHERE s.purpose = 'worship'"
    )).scalars())
    used = {row["ministry_key"] for row in rows if row["ministry_key"]}
    explicit = {legacy_ministry_type(row["name"]) for row in rows if not row["ministry_key"]}
    # When several legacy ministries look alike, prefer the one already connected to the feature.
    def priority(row):
        return (row["id"] not in reader_ids | worship_ids, not row["active"], row["id"])

    for row in sorted(rows, key=priority):
        row_id, key = row["id"], row["ministry_key"]
        label = None
        if not key:
            candidate = legacy_ministry_type(row["name"])
            if not candidate:
                if row_id in reader_ids and CORPORATE_READING not in explicit:
                    candidate = CORPORATE_READING
                elif row_id in worship_ids and WORSHIP not in explicit:
                    candidate = WORSHIP
            if candidate and candidate not in used:
                key = candidate
            else:
                label = clean_label(row["name"]) or f"Ministry {row_id}"
                key = custom_key(label)
                if key in used:
                    label = f"{label} (existing #{row_id})"
                    key = f"custom:legacy-{row_id}"
            used.add(key)
        connection.execute(text(
            "UPDATE ministries SET ministry_key = :key, custom_type_label = :label, "
            "address_map_enabled = :address_map, roster_enabled = :roster WHERE id = :id"
        ), dict(id=row_id, key=key, label=label,
                address_map=bool(row["show_in_main_menu"] or key == BIBLE_STUDY),
                roster=row_id in duty_ids or key == CORPORATE_READING))
