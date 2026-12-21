"""Reviewed merge of unlinked directory identities, never accounts or role grants."""

from datetime import UTC, date, datetime
from decimal import Decimal
from hashlib import sha256
import json

from fastapi import HTTPException
from sqlalchemy import delete, or_, select, update
from sqlalchemy.exc import IntegrityError

from src.app.access.service import lock_access_changes
from src.app.audit.daos.auditDAO import AuditDAO
from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldValue
from src.app.customfields.validation import display_custom_value
from src.app.events.models.database.models import NamedServiceTemplate
from src.app.groups.models.database.models import GroupMembership, GroupRole
from src.app.imports.models.database.models import ExternalReference
from src.app.media.models.database.models import MediaItem
from src.app.people.models.database import models
from src.app.people.personFields import INVERSE_RELATIONSHIP, SENSITIVE_PERSON_FIELDS, WRITABLE_PERSON_COLUMNS
from src.app.users.models.database.models import User

MERGE_HISTORY_FIELD = "merged_into_person_id"
PROFILE_FIELDS = tuple(
    field for field in WRITABLE_PERSON_COLUMNS
    if field != "lifecycle_status" and field not in SENSITIVE_PERSON_FIELDS
)
MERGE_FIELDS = PROFILE_FIELDS + tuple(sorted(SENSITIVE_PERSON_FIELDS)) + ("exclude_from_member_maps",)
RELATED_BLOCK = "The duplicate has linked records that must be resolved before merging."
STATE_BLOCK = "A group membership differs between the two records or is a leadership role. Resolve it before merging."
SIDES = {"survivor", "archived"}
VALUE_COLUMNS = (
    "value_text", "value_number", "value_decimal", "value_date", "value_bool", "value_json",
)

# Distinct keys move onto the survivor. Matching keys stay on the archive.
COLLECTIONS = (
    (models.PersonEmail.__table__, ("email",), "email addresses"),
    (models.PersonPhone.__table__, ("number", "phone_type"), "phone numbers"),
    (models.PeopleAddress.__table__, ("address_id",), "addresses"),
    (models.PersonCategoryLink.__table__, ("category_id",), "categories"),
    (models.PersonServiceType.__table__, ("service_type_id",), "service types"),
)


def _blank(value):
    if isinstance(value, bool):
        return False
    return value is None or (isinstance(value, str) and not value.strip())


def _same(left, right):
    if _blank(left) and _blank(right):
        return True
    return left == right


def _show(value):
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    return value


def _key(row, keys):
    return tuple(str(row[k]).casefold() if k == "email" else row[k] for k in keys)


def _choices_dict(choices):
    if choices is None:
        return {}
    if hasattr(choices, "model_dump"):
        return choices.model_dump()
    return dict(choices)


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

    def _effect(self, label, moved, retained):
        if moved or retained:
            self.effects.append({"label": label, "move": moved, "leave_on_archived": retained})

    def _relationships(self, survivor, archived):
        t = models.PersonRelationship.__table__
        ids = (survivor, archived)
        rows = self._pairs(t, or_(t.c.person_id.in_(ids), t.c.related_person_id.in_(ids)))
        keys = {(r.person_id, r.related_person_id, r.relationship_type) for r in rows
                if archived not in (r.person_id, r.related_person_id)}
        moved, retained = 0, 0
        planned = []
        for row in rows:
            if archived not in (row.person_id, row.related_person_id):
                continue
            left = survivor if row.person_id == archived else row.person_id
            right = survivor if row.related_person_id == archived else row.related_person_id
            key = left, right, row.relationship_type
            inverse = right, left, INVERSE_RELATIONSHIP.get(row.relationship_type, "other")
            if left == right:
                self.blockers.add("The two profiles are already linked as relatives. Remove that link before merging.")
                continue
            if key in keys or inverse in keys:
                retained += 1
                continue
            keys.add(key)
            planned.append(update(t).where(t.c.id == row.id).values(person_id=left, related_person_id=right))
            moved += 1
        self._effect("relationships", moved, retained)
        return planned

    def _group_memberships(self, survivor, archived):
        t = GroupMembership.__table__
        rows = self._pairs(t, t.c.person_id.in_((survivor, archived)))
        roles = GroupRole.__table__
        privileged = set(self.db.scalars(select(roles.c.id).where(
            or_(roles.c.is_leader.is_(True), roles.c.designation.in_(("leader", "main-leader", "administrator")))
        )))
        target = {r.group_id: r for r in rows if r.person_id == survivor}
        moved, collapsed = 0, 0
        planned = []
        for row in rows:
            if row.person_id != archived:
                continue
            old = target.get(row.group_id)
            if row.role_id in privileged or (old and any(
                old[name] != row[name] for name in ("role_id", "status", "date_joined", "date_left", "notes")
            )):
                self.blockers.add(STATE_BLOCK)
            elif old:
                planned.append(delete(t).where(t.c.id == row.id))
                collapsed += 1
            else:
                planned.append(update(t).where(t.c.id == row.id).values(person_id=survivor))
                moved += 1
        self._effect("group memberships", moved, 0)
        if collapsed:
            self.effects.append({"label": "identical group memberships combined", "move": collapsed, "leave_on_archived": 0})
        return planned

    def _collection_rows(self, table, survivor, archived):
        return self._pairs(table, table.c.person_id.in_((survivor, archived)))

    def _union_collection(self, table, keys, label, rows, survivor, archived):
        seen = {_key(row, keys) for row in rows if row.person_id == survivor}
        moved, retained = 0, 0
        planned = []
        kept_ids = [row.id for row in rows if row.person_id == survivor]
        for row in rows:
            if row.person_id != archived:
                continue
            key = _key(row, keys)
            if key in seen:
                retained += 1
                continue
            seen.add(key)
            planned.append(update(table).where(table.c.id == row.id).values(person_id=survivor, **(
                {"is_primary": False} if "is_primary" in table.c else {}
            )))
            kept_ids.append(row.id)
            moved += 1
        self._effect(label, moved, retained)
        return planned, kept_ids

    def _prepare(self, survivor_id, archived_id, *, lock=False):
        if survivor_id == archived_id:
            raise HTTPException(422, "Choose two different profiles.")
        self.lock = lock
        self.review, self.effects, self.blockers = [], [], set()
        if lock:
            lock_access_changes(self.db)
        t = models.Person.__table__
        ids = survivor_id, archived_id
        people = {r.id: r for r in self._pairs(t, t.c.id.in_(ids))}
        if len(people) != 2:
            raise HTTPException(404, "A profile was not found.")
        survivor, archived = (people[i] for i in ids)
        if any(row.archived_at or row.lifecycle_status == "archived" for row in people.values()):
            self.blockers.add("Both profiles must be active directory records.")
        user_table = User.__table__
        if self.db.scalar(select(user_table.c.id).where(user_table.c.person_id.in_(ids)).limit(1)):
            self.blockers.add("A profile is linked to a sign-in account. This merge does not change sign-in identity.")
        ext = ExternalReference.__table__
        if self.db.scalar(select(ext.c.id).where(ext.c.entity_type == "person", ext.c.entity_id == archived_id).limit(1)):
            self.blockers.add("The duplicate belongs to an import source. Keep the imported profile or reconcile it first.")
        if any(item.get("person_id") == archived_id
               for items in self.db.scalars(select(NamedServiceTemplate.items))
               for item in items or () if isinstance(item, dict)):
            self.blockers.add("The duplicate is assigned on a service template. Update that template first.")

        recognised = {table.name for table, _, _ in COLLECTIONS} | {
            models.PersonImage.__tablename__, models.SocialMediaLink.__tablename__,
            models.PersonRelationship.__tablename__, models.PersonStatusHistory.__tablename__,
            GroupMembership.__tablename__, User.__tablename__,
        }
        for table in t.metadata.sorted_tables:
            if table.name in recognised:
                continue
            for foreign_key in table.foreign_keys:
                if foreign_key.column is t.c.id and self.db.scalar(
                    select(foreign_key.parent).where(foreign_key.parent == archived_id).limit(1)
                ) is not None:
                    reason = {
                        "emergency_contacts": "The duplicate has emergency contacts. Review them separately before merging.",
                        "household_people": "The duplicate is part of a household. Resolve its household membership first.",
                        "households": "The duplicate leads a household. Resolve its household leadership first.",
                        "access_person_roles": "The duplicate has access roles. This merge does not transfer permissions.",
                    }.get(table.name, RELATED_BLOCK)
                    self.blockers.add(reason)

        self.survivor_id = survivor_id
        self.archived_id = archived_id
        self.survivor = survivor
        self.archived = archived
        self.relationship_writes = self._relationships(survivor_id, archived_id)
        self.group_writes = self._group_memberships(survivor_id, archived_id)
        self.collections = {
            table.name: self._collection_rows(table, survivor_id, archived_id)
            for table, _, _ in COLLECTIONS
        }
        self.photos = self._collection_rows(models.PersonImage.__table__, survivor_id, archived_id)
        self.social_links = self._collection_rows(models.SocialMediaLink.__table__, survivor_id, archived_id)
        custom_table = CustomFieldValue.__table__
        self.custom_rows = self._pairs(
            custom_table, (custom_table.c.entity_type == "person") & custom_table.c.entity_id.in_(ids),
        )
        self.fields = self._field_comparison()
        self.custom_fields = self._custom_comparison()
        self.social_comparison = self._social_comparison()
        self.photo_conflict = bool(
            any(row.person_id == survivor_id for row in self.photos)
            and any(row.person_id == archived_id for row in self.photos)
        )
        self._preview_collection_effects()
        token = sha256(json.dumps([ids, self.review], sort_keys=True, default=str).encode()).hexdigest()
        self.token = token
        return token

    def _field_comparison(self):
        fields = []
        for name in MERGE_FIELDS:
            survivor = self.survivor[name]
            archived = self.archived[name]
            conflict = not _blank(survivor) and not _blank(archived) and not _same(survivor, archived)
            if conflict:
                value = None
            elif not _blank(survivor):
                value = survivor
            else:
                value = archived if not _blank(archived) else survivor
            fields.append({
                "name": name,
                "survivor": _show(survivor),
                "archived": _show(archived),
                "conflict": conflict,
                "value": _show(value),
            })
        return fields

    def _custom_value(self, row, field_type):
        if row is None:
            return None
        return _show(display_custom_value(field_type, row))

    def _custom_comparison(self):
        definitions = {
            row.id: row for row in self.db.scalars(select(CustomFieldDefinition).where(
                CustomFieldDefinition.entity_type == "person",
                CustomFieldDefinition.id.in_({item.field_id for item in self.custom_rows} or {0}),
            ))
        }
        by_side = {"survivor": {}, "archived": {}}
        for row in self.custom_rows:
            side = "survivor" if row.entity_id == self.survivor_id else "archived"
            by_side[side][row.field_id] = row
        field_ids = sorted(set(by_side["survivor"]) | set(by_side["archived"]))
        compared = []
        for field_id in field_ids:
            definition = definitions.get(field_id)
            field_type = definition.field_type if definition else "text"
            survivor_row = by_side["survivor"].get(field_id)
            archived_row = by_side["archived"].get(field_id)
            survivor_value = self._custom_value(survivor_row, field_type)
            archived_value = self._custom_value(archived_row, field_type)
            both = survivor_row is not None and archived_row is not None
            conflict = both and not _same(survivor_value, archived_value)
            compared.append({
                "field_id": field_id,
                "name": definition.name if definition else str(field_id),
                "field_type": field_type,
                "survivor": None if survivor_row is None else {"id": survivor_row.id, "value": survivor_value},
                "archived": None if archived_row is None else {"id": archived_row.id, "value": archived_value},
                "conflict": conflict,
                "value": None if conflict else (survivor_value if survivor_row is not None else archived_value),
            })
        return compared

    def _social_comparison(self):
        by_type = {}
        for row in self.social_links:
            by_type.setdefault(row.type, []).append(row)
        compared = []
        for link_type, rows in by_type.items():
            survivor_rows = [row for row in rows if row.person_id == self.survivor_id]
            archived_rows = [row for row in rows if row.person_id == self.archived_id]
            urls = {row.url for row in rows}
            conflict = bool(survivor_rows and archived_rows and len(urls) > 1)
            compared.append({
                "type": link_type,
                "conflict": conflict,
                "rows": [{
                    "id": row.id, "person_id": row.person_id, "type": row.type, "url": row.url,
                } for row in rows],
            })
        return compared

    def _preview_collection_effects(self):
        for table, keys, label in COLLECTIONS:
            rows = self.collections[table.name]
            seen = {_key(row, keys) for row in rows if row.person_id == self.survivor_id}
            moved = retained = 0
            for row in rows:
                if row.person_id != self.archived_id:
                    continue
                if _key(row, keys) in seen:
                    retained += 1
                else:
                    seen.add(_key(row, keys))
                    moved += 1
            self._effect(label, moved, retained)
        survivor_images = {row.image_id for row in self.photos if row.person_id == self.survivor_id}
        photo_moved = photo_retained = 0
        for row in self.photos:
            if row.person_id != self.archived_id:
                continue
            if self.photo_conflict or row.image_id in survivor_images:
                photo_retained += 1
            else:
                photo_moved += 1
        self._effect("photos", photo_moved, photo_retained)
        social_moved = social_retained = 0
        survivor_types = {row.type for row in self.social_links if row.person_id == self.survivor_id}
        for row in self.social_links:
            if row.person_id != self.archived_id:
                continue
            if row.type in survivor_types:
                social_retained += 1
            else:
                social_moved += 1
        self._effect("social links", social_moved, social_retained)
        custom_moved = custom_retained = 0
        survivor_fields = {row.field_id for row in self.custom_rows if row.entity_id == self.survivor_id}
        for row in self.custom_rows:
            if row.entity_id != self.archived_id:
                continue
            if row.field_id in survivor_fields:
                custom_retained += 1
            else:
                custom_moved += 1
        self._effect("custom fields", custom_moved, custom_retained)

    def _address_payload(self, rows):
        address_ids = {row.address_id for row in rows}
        addresses = {}
        if address_ids:
            for address in self.db.execute(
                select(models.Address.__table__).where(models.Address.__table__.c.id.in_(address_ids))
            ).mappings():
                addresses[address.id] = {key: _show(address[key]) for key in address.keys()}
        return [{
            "id": row.id,
            "person_id": row.person_id,
            "address_id": row.address_id,
            "is_primary": bool(row.is_primary),
            "address": addresses.get(row.address_id),
        } for row in rows]

    def _photo_payload(self):
        image_ids = {row.image_id for row in self.photos}
        media = {}
        if image_ids:
            for item in self.db.execute(
                select(MediaItem.__table__).where(MediaItem.__table__.c.id.in_(image_ids))
            ).mappings():
                media[item.id] = {"id": item.id, "filename": item.filename, "content_type": item.content_type}
        return [{
            "id": row.id,
            "person_id": row.person_id,
            "image_id": row.image_id,
            "created": _show(row.created),
            "image": media.get(row.image_id),
        } for row in self.photos]

    def _named_links(self, rows, id_field, model, label_field="name"):
        ids = {row[id_field] for row in rows}
        names = {}
        if ids:
            table = model.__table__
            for item in self.db.execute(select(table).where(table.c.id.in_(ids))).mappings():
                names[item.id] = item[label_field]
        payload = []
        for row in rows:
            item = {"id": row.id, "person_id": row.person_id, id_field: row[id_field], "name": names.get(row[id_field])}
            payload.append(item)
        return payload

    def preview(self, survivor_id, archived_id, *, lock=False):
        self._prepare(survivor_id, archived_id, lock=lock)
        emails = self.collections[models.PersonEmail.__tablename__]
        phones = self.collections[models.PersonPhone.__tablename__]
        addresses = self.collections[models.PeopleAddress.__tablename__]
        return {
            "token": self.token,
            "survivor_id": survivor_id,
            "archived_id": archived_id,
            "fields": self.fields,
            "emails": [{
                "id": row.id, "person_id": row.person_id, "email": row.email,
                "is_primary": bool(row.is_primary), "label": row.label,
            } for row in emails],
            "phones": [{
                "id": row.id, "person_id": row.person_id, "number": row.number,
                "phone_type": row.phone_type, "is_primary": bool(row.is_primary), "label": row.label,
            } for row in phones],
            "addresses": self._address_payload(addresses),
            "photos": self._photo_payload(),
            "social_links": [{
                "id": row.id, "person_id": row.person_id, "type": row.type, "url": row.url,
            } for row in self.social_links],
            "categories": self._named_links(
                self.collections[models.PersonCategoryLink.__tablename__],
                "category_id", models.PeopleCategory,
            ),
            "service_types": self._named_links(
                self.collections[models.PersonServiceType.__tablename__],
                "service_type_id", models.ServiceType,
            ),
            "custom_fields": self.custom_fields,
            "choices_required": {
                "fields": [field["name"] for field in self.fields if field["conflict"]],
                "custom_fields": [field["field_id"] for field in self.custom_fields if field["conflict"]],
                "social_links": [item["type"] for item in self.social_comparison if item["conflict"]],
                "photos": self.photo_conflict,
                "primary_email": self._primary_required(models.PersonEmail.__table__, ("email",)),
                "primary_phone": self._primary_required(models.PersonPhone.__table__, ("number", "phone_type")),
                "primary_address": self._primary_required(models.PeopleAddress.__table__, ("address_id",)),
            },
            "effects": self.effects,
            "blockers": sorted(self.blockers),
        }

    def _surviving_ids(self, table, keys):
        rows = self.collections[table.name]
        seen = {_key(row, keys) for row in rows if row.person_id == self.survivor_id}
        ids = [row.id for row in rows if row.person_id == self.survivor_id]
        for row in rows:
            if row.person_id != self.archived_id:
                continue
            key = _key(row, keys)
            if key in seen:
                continue
            seen.add(key)
            ids.append(row.id)
        return ids

    def _primary_required(self, table, keys):
        return len(self._surviving_ids(table, keys)) > 1

    def _side_value(self, field, side):
        if side not in SIDES:
            raise HTTPException(422, "Each field choice must be survivor or archived.")
        source = self.survivor if side == "survivor" else self.archived
        return source[field]

    def _custom_choice_map(self, raw):
        mapped = {}
        for key, value in (raw or {}).items():
            mapped[int(key)] = value
        return mapped

    def _plan_writes(self, choices):
        choices = _choices_dict(choices)
        field_choices = choices.get("fields") or {}
        custom_choices = self._custom_choice_map(choices.get("custom_fields"))
        social_choices = choices.get("social_links") or {}
        writes = []
        updates = {}
        chosen_fields = []
        for field in self.fields:
            name = field["name"]
            if field["conflict"]:
                side = field_choices.get(name)
                if side not in SIDES:
                    raise HTTPException(422, "Choose a value for each conflicting field.")
                updates[name] = self._side_value(name, side)
                chosen_fields.append(name)
            elif not _blank(self.survivor[name]):
                updates[name] = self.survivor[name]
            elif not _blank(self.archived[name]):
                updates[name] = self.archived[name]
            else:
                updates[name] = self.survivor[name]
        writes.append(update(models.Person.__table__).where(models.Person.__table__.c.id == self.survivor_id).values(**updates))

        writes.extend(self.relationship_writes)
        writes.extend(self.group_writes)

        surviving = {}
        for table, keys, label in COLLECTIONS:
            planned, kept_ids = self._union_collection(
                table, keys, label, self.collections[table.name], self.survivor_id, self.archived_id,
            )
            writes.extend(planned)
            surviving[table.name] = kept_ids

        writes.extend(self._primary_writes(
            models.PersonEmail.__table__, surviving[models.PersonEmail.__tablename__],
            choices.get("primary_email_id"), "email",
        ))
        writes.extend(self._primary_writes(
            models.PersonPhone.__table__, surviving[models.PersonPhone.__tablename__],
            choices.get("primary_phone_id"), "phone",
        ))
        writes.extend(self._primary_writes(
            models.PeopleAddress.__table__, surviving[models.PeopleAddress.__tablename__],
            choices.get("primary_address_id"), "address",
        ))
        writes.extend(self._photo_writes(choices.get("photo_ids")))
        writes.extend(self._social_writes(social_choices))
        writes.extend(self._custom_writes(custom_choices))
        writes.append(update(models.Person.__table__).where(models.Person.__table__.c.id == self.archived_id).values(
            archived_at=datetime.now(UTC).replace(tzinfo=None), lifecycle_status="archived",
        ))
        self.chosen_fields = chosen_fields
        return writes

    def _primary_writes(self, table, kept_ids, chosen_id, label):
        if not kept_ids:
            if chosen_id is not None:
                raise HTTPException(422, f"Choose a {label} that will remain on the surviving profile.")
            return []
        if len(kept_ids) == 1:
            chosen_id = kept_ids[0] if chosen_id is None else chosen_id
        if chosen_id is None:
            raise HTTPException(422, f"Choose which {label} is primary.")
        if chosen_id not in kept_ids:
            raise HTTPException(422, f"Choose a {label} that will remain on the surviving profile.")
        writes = []
        for row_id in kept_ids:
            writes.append(update(table).where(table.c.id == row_id).values(is_primary=row_id == chosen_id))
        return writes

    def _photo_writes(self, photo_ids):
        survivor_photos = [row for row in self.photos if row.person_id == self.survivor_id]
        archived_photos = [row for row in self.photos if row.person_id == self.archived_id]
        available = {row.id: row for row in self.photos}
        if self.photo_conflict:
            if photo_ids is None:
                raise HTTPException(422, "Choose which photos to keep.")
            keep = list(photo_ids)
        elif photo_ids is None:
            keep = [row.id for row in self.photos]
        else:
            keep = list(photo_ids)
        if len(keep) != len(set(keep)) or any(photo_id not in available for photo_id in keep):
            raise HTTPException(422, "Choose photos that belong to these profiles.")
        keep_set = set(keep)
        writes = []
        moved, retained = 0, 0
        seen_images = {row.image_id for row in survivor_photos if row.id in keep_set}
        for row in survivor_photos:
            if row.id not in keep_set:
                writes.append(delete(models.PersonImage.__table__).where(models.PersonImage.__table__.c.id == row.id))
        for row in archived_photos:
            if row.id in keep_set and row.image_id not in seen_images:
                writes.append(update(models.PersonImage.__table__).where(
                    models.PersonImage.__table__.c.id == row.id
                ).values(person_id=self.survivor_id))
                seen_images.add(row.image_id)
                moved += 1
            else:
                retained += 1
        self._effect("photos", moved, retained)
        return writes

    def _social_writes(self, social_choices):
        writes = []
        moved, retained = 0, 0
        survivor_types = {row.type: row for row in self.social_links if row.person_id == self.survivor_id}
        for item in self.social_comparison:
            rows = {row["id"]: row for row in item["rows"]}
            if item["conflict"]:
                chosen = social_choices.get(item["type"])
                if chosen not in rows:
                    raise HTTPException(422, "Choose a value for each conflicting social link.")
                for row in item["rows"]:
                    if row["id"] == chosen:
                        if row["person_id"] == self.archived_id:
                            writes.append(update(models.SocialMediaLink.__table__).where(
                                models.SocialMediaLink.__table__.c.id == row["id"]
                            ).values(person_id=self.survivor_id))
                            if item["type"] in survivor_types:
                                writes.append(delete(models.SocialMediaLink.__table__).where(
                                    models.SocialMediaLink.__table__.c.id == survivor_types[item["type"]].id
                                ))
                            moved += 1
                    elif row["person_id"] == self.archived_id:
                        retained += 1
                continue
            seen_types = set(survivor_types)
            for row in item["rows"]:
                if row["person_id"] != self.archived_id:
                    continue
                if row["type"] in seen_types:
                    retained += 1
                    continue
                writes.append(update(models.SocialMediaLink.__table__).where(
                    models.SocialMediaLink.__table__.c.id == row["id"]
                ).values(person_id=self.survivor_id))
                seen_types.add(row["type"])
                moved += 1
        self._effect("social links", moved, retained)
        return writes

    def _custom_writes(self, custom_choices):
        writes = []
        moved, retained = 0, 0
        survivor_rows = {row.field_id: row for row in self.custom_rows if row.entity_id == self.survivor_id}
        archived_rows = {row.field_id: row for row in self.custom_rows if row.entity_id == self.archived_id}
        table = CustomFieldValue.__table__
        for field in self.custom_fields:
            field_id = field["field_id"]
            survivor_row = survivor_rows.get(field_id)
            archived_row = archived_rows.get(field_id)
            if field["conflict"]:
                side = custom_choices.get(field_id)
                if side not in SIDES:
                    raise HTTPException(422, "Choose a value for each conflicting custom field.")
                if side == "archived":
                    writes.append(update(table).where(table.c.id == survivor_row.id).values(
                        **{column: archived_row[column] for column in VALUE_COLUMNS}
                    ))
                retained += 1
                continue
            if survivor_row is None and archived_row is not None:
                writes.append(update(table).where(table.c.id == archived_row.id).values(entity_id=self.survivor_id))
                moved += 1
            elif archived_row is not None:
                retained += 1
        self._effect("custom fields", moved, retained)
        return writes

    def apply(self, survivor_id, archived_id, token, choices, actor_user_id):
        plan = self.preview(survivor_id, archived_id, lock=True)
        if plan["blockers"]:
            raise HTTPException(409, "The merge is blocked. Review it again for details.")
        if plan["token"] != token:
            raise HTTPException(409, "A profile changed. Review the merge again before confirming.")
        preview_effects = list(self.effects)
        writes = self._plan_writes(choices)
        self.effects = preview_effects
        try:
            for statement in writes:
                self.db.execute(statement)
            self.db.add(models.PersonStatusHistory(
                person_id=archived_id, field_name=MERGE_HISTORY_FIELD, new_value=str(survivor_id),
                reason="Reviewed duplicate merge", changed_by_user_id=actor_user_id,
            ))
            AuditDAO(self.db).record("person", survivor_id, "merge", {
                "archived_person_id": archived_id,
                "fields_chosen": self.chosen_fields, "effects": self.effects,
            }, actor_user_id)
            self.db.commit()
        except IntegrityError as exc:
            self.db.rollback()
            raise HTTPException(409, "Related records changed. Review the merge again.") from exc
        return {"person_id": survivor_id, "archived_person_id": archived_id}
