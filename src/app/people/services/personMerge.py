"""Reviewed merge of unlinked directory identities, never accounts or role grants."""

from datetime import UTC, datetime
from hashlib import sha256
import json

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from src.app.access.service import lock_access_changes
from src.app.audit.daos.auditDAO import AuditDAO
from src.app.customfields.models.database.models import CustomFieldValue
from src.app.events.models.database.models import NamedServiceTemplate
from src.app.groups.models.database.models import GroupMembership, GroupRole
from src.app.imports.models.database.models import ExternalReference
from src.app.people.models.database import models
from src.app.people.personFields import INVERSE_RELATIONSHIP, SENSITIVE_PERSON_FIELDS, WRITABLE_PERSON_COLUMNS
from src.app.users.models.database.models import User

MERGE_HISTORY_FIELD = "merged_into_person_id"
PROFILE_FIELDS = tuple(
    field for field in WRITABLE_PERSON_COLUMNS
    if field != "lifecycle_status" and field not in SENSITIVE_PERSON_FIELDS
)
PRIVATE_BLOCK = "The duplicate has sensitive profile information. Review it separately before merging."
RELATED_BLOCK = "The duplicate has linked records that must be resolved before merging."
STATE_BLOCK = "A group membership differs between the two records or is a leadership role. Resolve it before merging."

# Common collections. Identical keys are not copied twice. Any differing data
# on a duplicate entry is preserved on the archived profile, not overwritten.
COLLECTIONS = (
    (models.PersonEmail.__table__, ("email",), "email addresses"),
    (models.PersonPhone.__table__, ("number", "phone_type"), "phone numbers"),
    (models.PeopleAddress.__table__, ("address_id",), "addresses"),
    (models.PersonImage.__table__, ("image_id",), "photos"),
    (models.PersonCategoryLink.__table__, ("category_id",), "categories"),
    (models.PersonServiceType.__table__, ("service_type_id",), "service types"),
    (models.SocialMediaLink.__table__, ("type",), "social links"),
)


def _blank(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _key(row, keys):
    return tuple(str(row[k]).casefold() if k == "email" else row[k] for k in keys)


class PersonMerge:
    def __init__(self, db):
        self.db = db

    def _pairs(self, table, predicate):
        stmt = select(table).where(predicate).order_by(*table.primary_key.columns)
        if self.lock:
            stmt = stmt.with_for_update()
        rows = self.db.execute(stmt).mappings().all()
        self.review.append((table.name, [dict(row) for row in rows]))
        return rows

    def _collection(self, table, keys, label, primary, duplicate):
        predicate = table.c.person_id.in_((primary, duplicate))
        rows = self._pairs(table, predicate)
        seen = {_key(row, keys) for row in rows if row.person_id == primary}
        primary_exists = any(row.person_id == primary for row in rows)
        preserve_photo = table is models.PersonImage.__table__ and primary_exists
        has_primary = "is_primary" in table.c and any(row.person_id == primary and row.is_primary for row in rows)
        moved, retained = 0, 0
        for row in rows:
            if row.person_id != duplicate:
                continue
            key = _key(row, keys)
            if key in seen or preserve_photo:
                retained += 1
                continue
            seen.add(key)
            changes = {"person_id": primary}
            if "is_primary" in table.c and row.is_primary:
                preserve_primary = not (has_primary or primary_exists)
                changes["is_primary"] = preserve_primary
                has_primary |= preserve_primary
            self.writes.append(update(table).where(table.c.id == row.id).values(**changes))
            moved += 1
        self._effect(label, moved, retained)

    def _effect(self, label, moved, retained):
        if moved or retained:
            self.effects.append({"label": label, "move": moved, "leave_on_archived": retained})

    def _relationships(self, primary, duplicate):
        t = models.PersonRelationship.__table__
        ids = (primary, duplicate)
        rows = self._pairs(t, or_(t.c.person_id.in_(ids), t.c.related_person_id.in_(ids)))
        keys = {(r.person_id, r.related_person_id, r.relationship_type) for r in rows
                if duplicate not in (r.person_id, r.related_person_id)}
        moved, retained = 0, 0
        for row in rows:
            if duplicate not in (row.person_id, row.related_person_id):
                continue
            left = primary if row.person_id == duplicate else row.person_id
            right = primary if row.related_person_id == duplicate else row.related_person_id
            key = left, right, row.relationship_type
            inverse = right, left, INVERSE_RELATIONSHIP.get(row.relationship_type, "other")
            if left == right:
                self.blockers.add("The two profiles are already linked as relatives. Remove that link before merging.")
                continue
            if key in keys or inverse in keys:
                retained += 1
                continue
            keys.add(key)
            self.writes.append(update(t).where(t.c.id == row.id).values(person_id=left, related_person_id=right))
            moved += 1
        self._effect("relationships", moved, retained)

    def _group_memberships(self, primary, duplicate):
        t = GroupMembership.__table__
        rows = self._pairs(t, t.c.person_id.in_((primary, duplicate)))
        roles = GroupRole.__table__
        privileged = set(self.db.scalars(select(roles.c.id).where(
            or_(roles.c.is_leader.is_(True), roles.c.designation.in_(("leader", "main-leader", "administrator")))
        )))
        target = {r.group_id: r for r in rows if r.person_id == primary}
        moved, collapsed = 0, 0
        for row in rows:
            if row.person_id != duplicate:
                continue
            old = target.get(row.group_id)
            if row.role_id in privileged or (old and any(
                old[name] != row[name] for name in ("role_id", "status", "date_joined", "date_left", "notes")
            )):
                self.blockers.add(STATE_BLOCK)
            elif old:
                self.writes.append(delete(t).where(t.c.id == row.id))
                collapsed += 1
            else:
                self.writes.append(update(t).where(t.c.id == row.id).values(person_id=primary))
                moved += 1
        self._effect("group memberships", moved, 0)
        if collapsed:
            self.effects.append({"label": "identical group memberships combined", "move": collapsed, "leave_on_archived": 0})

    def _custom_fields(self, primary, duplicate):
        t = CustomFieldValue.__table__
        rows = self._pairs(t, (t.c.entity_type == "person") & t.c.entity_id.in_((primary, duplicate)))
        found = {row.field_id for row in rows if row.entity_id == primary}
        moved, retained = 0, 0
        for row in rows:
            if row.entity_id != duplicate:
                continue
            if row.field_id in found:
                retained += 1
            else:
                self.writes.append(update(t).where(t.c.id == row.id).values(entity_id=primary))
                moved += 1
        self._effect("custom fields", moved, retained)

    def preview(self, primary_id, duplicate_id, *, lock=False):
        if primary_id == duplicate_id:
            raise HTTPException(422, "Choose two different profiles.")
        self.lock = lock
        self.review, self.writes, self.effects, self.blockers = [], [], [], set()
        if lock:
            lock_access_changes(self.db)
        t = models.Person.__table__
        ids = primary_id, duplicate_id
        people = {r.id: r for r in self._pairs(t, t.c.id.in_(ids))}
        if len(people) != 2:
            raise HTTPException(404, "A profile was not found.")
        primary, duplicate = (people[i] for i in ids)
        if any(row.archived_at or row.lifecycle_status == "archived" for row in people.values()):
            self.blockers.add("Both profiles must be active directory records.")
        user_table = User.__table__
        if self.db.scalar(select(user_table.c.id).where(user_table.c.person_id.in_(ids)).limit(1)):
            self.blockers.add("A profile is linked to a sign-in account. This merge does not change sign-in identity.")
        ext = ExternalReference.__table__
        if self.db.scalar(select(ext.c.id).where(ext.c.entity_type == "person", ext.c.entity_id == duplicate_id).limit(1)):
            self.blockers.add("The duplicate belongs to an import source. Keep the imported profile or reconcile it first.")
        if any(not _blank(duplicate[field]) for field in SENSITIVE_PERSON_FIELDS):
            self.blockers.add(PRIVATE_BLOCK)
        if any(item.get("person_id") == duplicate_id
               for items in self.db.scalars(select(NamedServiceTemplate.items))
               for item in items or () if isinstance(item, dict)):
            self.blockers.add("The duplicate is assigned on a service template. Update that template first.")

        recognised = {table.name for table, _, _ in COLLECTIONS} | {
            models.PersonRelationship.__tablename__, models.PersonStatusHistory.__tablename__,
            GroupMembership.__tablename__, User.__tablename__,
        }
        # Default-deny references without an explicitly reviewed merge rule.
        for table in t.metadata.sorted_tables:
            if table.name in recognised:
                continue
            for foreign_key in table.foreign_keys:
                if foreign_key.column is t.c.id and self.db.scalar(
                    select(foreign_key.parent).where(foreign_key.parent == duplicate_id).limit(1)
                ) is not None:
                    reason = {
                        "emergency_contacts": "The duplicate has emergency contacts. Review them separately before merging.",
                        "household_people": "The duplicate is part of a household. Resolve its household membership first.",
                        "households": "The duplicate leads a household. Resolve its household leadership first.",
                        "access_person_roles": "The duplicate has access roles. This merge does not transfer permissions.",
                    }.get(table.name, RELATED_BLOCK)
                    self.blockers.add(reason)

        self._relationships(primary_id, duplicate_id)
        self._group_memberships(primary_id, duplicate_id)
        self._custom_fields(primary_id, duplicate_id)
        for table, keys, label in COLLECTIONS:
            self._collection(table, keys, label, primary_id, duplicate_id)

        copied = {key: duplicate[key] for key in PROFILE_FIELDS if _blank(primary[key]) and not _blank(duplicate[key])}
        conflicts = {key: {"keep": primary[key], "archive": duplicate[key]} for key in PROFILE_FIELDS
                     if not _blank(primary[key]) and not _blank(duplicate[key]) and primary[key] != duplicate[key]}
        updates = dict(copied)
        if duplicate.exclude_from_member_maps and not primary.exclude_from_member_maps:
            updates["exclude_from_member_maps"] = True
            self.effects.append({"label": "member-map privacy exclusion", "move": 1, "leave_on_archived": 0})
        if updates:
            self.writes.append(update(t).where(t.c.id == primary_id).values(**updates))
        self.writes.append(update(t).where(t.c.id == duplicate_id).values(
            archived_at=datetime.now(UTC).replace(tzinfo=None), lifecycle_status="archived",
        ))
        token = sha256(json.dumps([ids, self.review], sort_keys=True, default=str).encode()).hexdigest()
        return {"token": token, "copy_fields": list(copied), "conflicts": conflicts, "effects": self.effects,
                "blockers": sorted(self.blockers)}

    def apply(self, primary_id, duplicate_id, token, actor_user_id):
        plan = self.preview(primary_id, duplicate_id, lock=True)
        if plan["blockers"]:
            raise HTTPException(409, "The merge is blocked. Review it again for details.")
        if plan["token"] != token:
            raise HTTPException(409, "A profile changed. Review the merge again before confirming.")
        try:
            for statement in self.writes:
                self.db.execute(statement)
            self.db.add(models.PersonStatusHistory(
                person_id=duplicate_id, field_name=MERGE_HISTORY_FIELD, new_value=str(primary_id),
                reason="Reviewed duplicate merge", changed_by_user_id=actor_user_id,
            ))
            AuditDAO(self.db).record("person", primary_id, "merge", {
                "archived_person_id": duplicate_id,
                "fields_filled": plan["copy_fields"], "effects": plan["effects"],
            }, actor_user_id)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise HTTPException(409, "Related records changed. Review the merge again.") from exc
        return {"person_id": primary_id, "archived_person_id": duplicate_id}
