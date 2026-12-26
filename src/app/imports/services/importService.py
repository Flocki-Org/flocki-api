import datetime
import logging
import re
from collections import defaultdict
from enum import Enum

from fastapi import Depends

from src.app.domain_events import registry as domain_events
from src.app.audit.daos.auditDAO import ImportDAO
from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldOption
from src.app.customfields.models.fields import CustomFieldValueInput, CustomFieldOptionInput
from src.app.customfields.services.customFieldService import CustomFieldService
from src.app.database import SessionLocal, get_db
from src.app.groups.models.database.models import Group, GroupCategory, GroupMembership, GroupRole
from src.app.groups.services.groupService import GroupService
from src.app.imports.models.bundle import ImportBundle, ImportHousehold
from src.app.people.factories.peopleFactory import PeopleFactory
from src.app.people.models.database.models import (
    Address, Household, PeopleAddress, PeopleCategory, Person, PersonCategoryLink,
    PersonEmail, PersonPhone, PersonRelationship, PersonStatusHistory,
)
from src.app.people.models.people import CreatePerson
from src.app.people.personFields import INVERSE_RELATIONSHIP, WRITABLE_PERSON_COLUMNS
from src.app.people.services.addressParts import normalize_address


logger = logging.getLogger(__name__)
_IMPORT_FAILED = "Could not import this row. Check its data and try again."


class ImportProblem(Enum):
    PERSON_NAME_REQUIRED = "A person import needs a name"
    PERSON_REFERENCE_MISSING = "Stored person reference no longer exists"
    HOUSEHOLD_ADDRESS_REQUIRED = "A new household import needs an address"
    GROUP_CATEGORY_UNKNOWN = "Unknown group category"
    GROUP_UNKNOWN = "Unknown group"
    CUSTOM_FIELD_UNKNOWN = "Unknown custom field"
    PERSON_UNKNOWN = "Unknown person"
    PERSON_CATEGORY_UNKNOWN = "Person category was not imported"
    FAMILY_PRIMARY_UNAVAILABLE = "Family needs exactly one known primary contact"
    FAMILY_ROLE_UNKNOWN = "Family role has no native mapping"
    FAMILY_CONFLICT = "Person already belongs to a different household"


_PUBLIC_IMPORT_MESSAGES = {problem.value: problem.value for problem in ImportProblem}


class ImportRowError(ValueError):
    """An expected validation error with a server-defined public reason."""

    def __init__(self, problem: ImportProblem):
        super().__init__()
        self.problem = problem


def public_import_message(message: str) -> str:
    # Historic rows may contain diagnostics. Return a server-owned constant,
    # never the stored text (even when it matches an approved message).
    return _PUBLIC_IMPORT_MESSAGES.get(message, _IMPORT_FAILED)


class ImportService:
    """Idempotent import keyed by source + entity type + external id.

    Importing the same payload twice updates the original rows instead of
    creating duplicates. Unknown source fields are kept on the external reference.
    """

    def __init__(self, db: SessionLocal = Depends(get_db), import_dao: ImportDAO = Depends(ImportDAO),
                 people_factory: PeopleFactory = Depends(PeopleFactory),
                 custom_field_service: CustomFieldService = Depends(CustomFieldService),
                 group_service: GroupService = Depends(GroupService)):
        self.db = db
        self.import_dao = import_dao
        self.people_factory = people_factory
        self.custom_field_service = custom_field_service
        self.group_service = group_service

    def import_bundle(self, bundle: ImportBundle, *, actor_user_id=None):
        source = bundle.source or "elvanto"
        # Categories must exist before assigning a person's source category.
        categories = self._each(source, "category", bundle.categories, self._upsert_category)
        people = self._each(
            source, "person", bundle.people,
            lambda source, record: self._upsert_person(source, record, actor_user_id=actor_user_id),
        )
        warnings = self._people_warnings(source, bundle.people, people["errors"])
        households = self._each(source, "household", bundle.households, self._upsert_household)
        if source.casefold() == "elvanto":
            self._import_families(source, bundle, households, warnings,
                                  {row["external_id"] for row in people["errors"]})
        return {
            "people": people,
            "categories": categories,
            "custom_fields": self._each(source, "custom_field", bundle.custom_fields, self._upsert_custom_field),
            "households": households,
            "groups": self._each(source, "group", bundle.groups, self._upsert_group),
            "memberships": self._each(source, "group_membership", bundle.memberships, self._upsert_membership),
            "custom_field_values": self._each(source, "custom_field_value", bundle.custom_field_values, self._upsert_custom_value),
            "warnings": warnings,
        }

    def errors(self, source=None):
        return [
            {
                "id": row.id,
                "source": row.source,
                "entity_type": row.entity_type,
                "external_id": row.external_id,
                "message": public_import_message(row.message),
                "created_at": row.created_at.isoformat() if row.created_at else None,
            }
            for row in self.import_dao.list_errors(source)
        ]

    def _each(self, source, entity_type, records, handler):
        created = updated = 0
        errors = []
        for record in records:
            external_id = getattr(record, "external_id", None)
            try:
                action = handler(source, record)
                self.db.commit()
                if action == "created":
                    created += 1
                else:
                    updated += 1
            except Exception as exc:
                self.db.rollback()
                if isinstance(exc, ImportRowError):
                    # The mapper never reads exception text or arguments.
                    problem = exc.problem
                    message = problem.value if isinstance(problem, ImportProblem) else _IMPORT_FAILED
                else:
                    message = _IMPORT_FAILED
                    logger.warning("Import row failed (%s, %s)", entity_type, type(exc).__name__)
                self.import_dao.add_error(source, entity_type, external_id, message, self._raw(record))
                errors.append({"external_id": external_id, "message": message})
        return {"created": created, "updated": updated, "errors": errors}

    def _upsert_person(self, source, record, *, actor_user_id=None):
        if not any([record.first_name, record.last_name, record.preferred_name]):
            raise ImportRowError(ImportProblem.PERSON_NAME_REQUIRED)
        ref = self.import_dao.get_reference(source, "person", record.external_id)
        if ref:
            person = self.db.get(Person, ref.entity_id)
            if person is None:
                raise ImportRowError(ImportProblem.PERSON_REFERENCE_MISSING)
            # Validate updates exactly as new rows rather than bypassing validation.
            self._person_payload(record)
        else:
            person = self.people_factory.create_person_entity_from_create_person(self._person_payload(record))
            self.db.add(person)
            self.db.flush()
        prior = (ref.raw_payload or {}) if ref else {}
        if ref:
            self._update_profile_contacts(person, record)
        self._assign_person(person, record, prior)
        self._assign_person_category(source, person, record)
        if record.phone:
            self._assign_home_phone(source, person, record)
        for prefix, native_type in (("home", "home"), ("mailing", "postal")):
            if address := record.address_parts(prefix):
                self._assign_person_address(source, person, record.external_id, native_type, address)
        # Preserve missing-on-this-run source fields. Explicit false stays false;
        # account status is provenance only, never an invitation or permission.
        self.import_dao.save_reference(source, "person", person.id, record.external_id,
                                       {**prior, **self._raw(record, only_supplied=True)})
        if not ref:
            domain_events.publish(self.db, "person.created", entity_id=person.id, actor_id=actor_user_id, scope_id=None)
        return "updated" if ref else "created"

    def _person_payload(self, record):
        return CreatePerson(first_name=record.first_name, last_name=record.last_name,
                            preferred_name=record.preferred_name, email=record.email,
                            mobile_number=record.mobile_number, gender=record.gender,
                            marital_status=record.marital_status)

    def _update_profile_contacts(self, person, record):
        # Keep the structured contacts in step with the imported legacy fields
        # without deleting contact methods entered manually in Flocki.
        if record.email and record.email != person.email:
            row = next((r for r in person.emails if r.email == record.email), None)
            if row is None:
                row = PersonEmail(person=person, email=record.email)
                self.db.add(row)
            for email in person.emails:
                email.is_primary = email is row
        if record.mobile_number and record.mobile_number != person.mobile_number:
            row = next((r for r in person.phones if r.phone_type == "mobile"
                        and r.number == record.mobile_number), None)
            if row is None:
                row = PersonPhone(person=person, number=record.mobile_number, phone_type="mobile")
                self.db.add(row)
            for phone in person.phones:
                phone.is_primary = phone is row

    def _assign_person(self, person, record, prior):
        date_fields = {
            "date_of_birth", "marriage_date", "registered_date", "member_since", "date_first_attended",
            "baptism_date", "confirmation_date", "date_joined", "date_membership_ended",
        }
        data = record.model_dump(exclude_unset=True)
        if record.date_added and "registered_date" not in data:
            data["registered_date"] = record.date_added
        before = person.lifecycle_status
        for name in WRITABLE_PERSON_COLUMNS:
            value = data.get(name)
            if value in (None, ""):
                continue
            if name in date_fields and isinstance(value, str):
                value = datetime.date.fromisoformat(value[:10])
            setattr(person, name, value)
        if record.archived is True:
            person.lifecycle_status = "archived"
        elif record.archived is False and prior.get("archived") is True and person.lifecycle_status == "archived":
            # Undo only an archive imported from this source, never a local
            # archive on a person whose source has always said not archived.
            history = (
                self.db.query(PersonStatusHistory)
                .filter_by(person_id=person.id, field_name="lifecycle_status")
                .order_by(PersonStatusHistory.id.desc()).first()
            )
            if history and history.new_value == "archived" and history.reason == "Imported archive status":
                person.lifecycle_status = history.previous_value
        if person.lifecycle_status == "archived":
            person.archived_at = person.archived_at or datetime.datetime.now(datetime.UTC).replace(tzinfo=None)
        elif before == "archived":
            person.archived_at = None
        if before != person.lifecycle_status:
            self.db.add(PersonStatusHistory(person_id=person.id, field_name="lifecycle_status",
                                            previous_value=before, new_value=person.lifecycle_status,
                                            reason="Imported archive status" if record.archived is not None
                                            else "Imported lifecycle status"))
        if record.volunteer is not None and not (record.model_extra or {}).get("volunteer_status"):
            person.volunteer_status = "volunteer" if record.volunteer else "not_volunteering"

    def _assign_person_category(self, source, person, record):
        if "category_external_id" not in record.model_fields_set:
            return
        category_ref = (self.import_dao.get_reference(source, "person_category", record.category_external_id)
                        if record.category_external_id else None)
        category = self.db.get(PeopleCategory, category_ref.entity_id) if category_ref else None
        if record.category_external_id and category is None:
            return  # Report this without discarding the person's other data.
        managed = self.import_dao.get_reference(source, "person_category_link", record.external_id)
        old_link = self.db.get(PersonCategoryLink, managed.entity_id) if managed else None
        if old_link and old_link.person_id == person.id and (category is None or old_link.category_id != category.id):
            self.db.delete(old_link)
        if managed:
            self.db.delete(managed)
            self.db.flush()
        if category is None:
            return
        existing = self.db.query(PersonCategoryLink).filter_by(person_id=person.id, category_id=category.id).first()
        if existing is None:
            existing = PersonCategoryLink(person_id=person.id, category_id=category.id)
            self.db.add(existing)
            self.db.flush()
        elif old_link is not existing:
            return  # An existing local tag stays locally owned.
        self.import_dao.save_reference(source, "person_category_link", existing.id,
                                       record.external_id, {"category_external_id": record.category_external_id})

    def _assign_home_phone(self, source, person, record):
        ref = self.import_dao.get_reference(source, "person_home_phone", record.external_id)
        phone = self.db.get(PersonPhone, ref.entity_id) if ref else None
        if phone and phone.person_id == person.id:
            phone.number = record.phone
            return
        if any(item.phone_type == "home" and item.number == record.phone for item in person.phones):
            return
        phone = PersonPhone(person=person, number=record.phone, phone_type="home")
        self.db.add(phone)
        self.db.flush()
        self.import_dao.save_reference(source, "person_home_phone", phone.id, record.external_id, {})

    def _assign_person_address(self, source, person, external_id, native_type, raw):
        entity_type = f"person_address_{native_type}"
        ref = self.import_dao.get_reference(source, entity_type, external_id)
        link = self.db.get(PeopleAddress, ref.entity_id) if ref else None
        parts = normalize_address({**raw, "type": native_type})
        if link and link.person_id == person.id:
            # Some address consumers share a household address. Don't mutate
            # any address other than the one created by this import.
            if link.address_id != (ref.raw_payload or {}).get("address_id"):
                return
            for key, value in parts.items():
                if key not in ("latitude", "longitude") or value is not None:
                    setattr(link.address, key, value)
            return
        link = PeopleAddress(person=person, address=Address(**parts),
                             is_primary=native_type == "home" and not person.addresses)
        self.db.add(link)
        self.db.flush()
        self.import_dao.save_reference(source, entity_type, link.id, external_id, {"address_id": link.address_id})

    def _people_warnings(self, source, people, errors):
        failed = {row["external_id"] for row in errors}
        warnings = []
        for record in people:
            if record.external_id in failed:
                continue
            if record.category_external_id:
                ref = self.import_dao.get_reference(source, "person_category", record.category_external_id)
                if not ref or not self.db.get(PeopleCategory, ref.entity_id):
                    warnings.append(self._warning(record.external_id, ImportProblem.PERSON_CATEGORY_UNKNOWN))
            for name in ("contact", "admin", "status", "suspended"):
                if getattr(record, name) is not None:
                    warnings.append({"external_id": record.external_id, "code": "source_only_person_field", "field": name})
            for name, value in sorted((record.model_extra or {}).items()):
                if name in WRITABLE_PERSON_COLUMNS or value in (None, "", [], {}):
                    continue
                # No values, arbitrary field names, raw notes or credentials
                # should be echoed in the import report.
                label = name if re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", name) else "(unrecognised key)"
                warnings.append({"external_id": record.external_id, "code": "unmapped_person_field", "field": label})
        return warnings

    @staticmethod
    def _warning(external_id, problem):
        return {"external_id": external_id, "code": problem.name.lower(), "message": problem.value}

    def _import_families(self, source, bundle, household_summary, warnings, failed):
        families = defaultdict(list)
        for record in bundle.people:
            if record.external_id in failed:
                continue
            if record.family_id and record.family_id not in {"0", "-1"}:
                families[record.family_id].append(record)
            elif record.family_relationship:
                warnings.append(self._warning(record.external_id, ImportProblem.FAMILY_PRIMARY_UNAVAILABLE))
        declared = {row.external_id for row in bundle.households}
        for family_id, records in families.items():
            try:
                created = self._import_family(source, family_id, records, declared, warnings)
                self.db.commit()
                household_summary["created"] += int(bool(created))
            except ImportRowError as exc:
                self.db.rollback()
                warnings.append(self._warning(family_id, exc.problem))
            except Exception as exc:
                self.db.rollback()
                logger.warning("Import family failed (%s)", type(exc).__name__)
                warnings.append({"external_id": family_id, "code": "family_import_failed", "message": _IMPORT_FAILED})

    def _import_family(self, source, family_id, records, declared, warnings):
        ref = self.import_dao.get_reference(source, "household", family_id)
        household = self.db.get(Household, ref.entity_id) if ref else None
        primary = [row for row in records if (row.family_relationship or "").strip().casefold() == "primary contact"]
        if len(primary) > 1 or (not primary and household is None):
            raise ImportRowError(ImportProblem.FAMILY_PRIMARY_UNAVAILABLE)
        members = [(record, self._require_person(source, record.external_id)) for record in records]
        leader = self._require_person(source, primary[0].external_id) if primary else household.leader
        if household is not None and household.leader_id != leader.id:
            # A source transfer between primary contacts must use a complete
            # normalised household row, rather than guessing from a subset.
            raise ImportRowError(ImportProblem.FAMILY_PRIMARY_UNAVAILABLE)
        for _, person in members:
            if any(not household or other.id != household.id for other in person.households):
                raise ImportRowError(ImportProblem.FAMILY_CONFLICT)
        created = household is None and family_id not in declared
        if created:
            address = primary[0].address_parts("home")
            if not address:
                raise ImportRowError(ImportProblem.HOUSEHOLD_ADDRESS_REQUIRED)
            self._upsert_household(source, ImportHousehold(
                external_id=family_id, name=primary[0].last_name,
                leader_external_id=primary[0].external_id,
                member_external_ids=[row.external_id for row in records], address=address,
            ))
            ref = self.import_dao.get_reference(source, "household", family_id)
            household = self.db.get(Household, ref.entity_id)
        elif household is None:
            return  # Original explicit household error explains this.
        for record, person in members:
            if person not in household.people:
                household.people.append(person)
            role = (record.family_relationship or "").strip().casefold()
            if person.id != leader.id and role:
                relationship = {
                    "spouse": "spouse", "child": "parent", "sibling": "sibling", "other": "other",
                    "partner": "partner", "grandfather": "grandchild", "grandmother": "grandchild",
                }.get(role)
                if relationship is None:
                    warnings.append(self._warning(record.external_id, ImportProblem.FAMILY_ROLE_UNKNOWN))
                else:
                    self._assign_family_relationship(source, family_id, record.external_id,
                                                     leader.id, person.id, relationship)
        return created

    def _assign_family_relationship(self, source, family_id, external_id, leader_id, person_id, relation):
        key = f"{family_id}:{external_id}"
        ref = self.import_dao.get_reference(source, "person_family_relationship", key)
        row = self.db.get(PersonRelationship, ref.entity_id) if ref else None
        if row and row.person_id == leader_id and row.related_person_id == person_id:
            if row.relationship_type == relation:
                return
            self.db.delete(row)
            self.db.flush()
        forward = self.db.query(PersonRelationship).filter_by(person_id=leader_id, related_person_id=person_id,
                                                              relationship_type=relation).first()
        reverse = self.db.query(PersonRelationship).filter_by(person_id=person_id, related_person_id=leader_id,
                                                              relationship_type=INVERSE_RELATIONSHIP[relation]).first()
        if forward or reverse:
            if ref:
                self.db.delete(ref)
            return  # A local relationship is not owned by this import.
        row = PersonRelationship(person_id=leader_id, related_person_id=person_id, relationship_type=relation)
        self.db.add(row)
        self.db.flush()
        self.import_dao.save_reference(source, "person_family_relationship", row.id, key, {})

    def _upsert_category(self, source, record):
        ref = self.import_dao.get_reference(source, f"{record.kind}_category", record.external_id)
        if record.kind == "group":
            model = GroupCategory
            entity_type = "group_category"
        else:
            model = PeopleCategory
            entity_type = "person_category"
        if ref:
            category = self.db.get(model, ref.entity_id)
            category.name = record.name
            category.description = record.description
            category.colour = record.colour
            self.import_dao.save_reference(source, entity_type, category.id, record.external_id, self._raw(record))
            return "updated"
        category = model(name=record.name, description=record.description, colour=record.colour, active=True)
        self.db.add(category)
        self.db.flush()
        self.import_dao.save_reference(source, entity_type, category.id, record.external_id, self._raw(record))
        return "created"

    def _upsert_custom_field(self, source, record):
        from src.app.customfields.validation import CustomFieldValidationError
        if record.entity_type != "person":
            raise CustomFieldValidationError("Only Person custom fields are supported")
        self.custom_field_service._validate_definition(
            record.field_type, [CustomFieldOptionInput(value=option) for option in record.options], None)
        ref = self.import_dao.get_reference(source, "custom_field", record.external_id)
        if ref:
            field = self.db.get(CustomFieldDefinition, ref.entity_id)
            if field is None or field.field_type != record.field_type or field.entity_type != record.entity_type:
                raise CustomFieldValidationError("Imported field type changed; review the mapping")
            # Once classified, local schema settings belong to the church.
            if field.tab_id is None:
                field.name = record.name
                field.description = record.description
                field.required = record.required
                known = {option.value for option in field.options}
                for index, option in enumerate(record.options):
                    if option not in known:
                        field.options.append(CustomFieldOption(value=option, label=option, display_order=index, active=True))
                field.revision += 1
            self.import_dao.save_reference(source, "custom_field", field.id, record.external_id, self._raw(record))
            return "updated"
        field = CustomFieldDefinition(
            name=record.name,
            field_type=record.field_type,
            entity_type=record.entity_type,
            description=record.description,
            required=record.required,
            active=True,
        )
        for index, option in enumerate(record.options):
            field.options.append(CustomFieldOption(value=option, label=option, display_order=index, active=True))
        self.db.add(field)
        self.db.flush()
        self.import_dao.save_reference(source, "custom_field", field.id, record.external_id, self._raw(record))
        return "created"

    def _upsert_household(self, source, record):
        leader = self._require_person(source, record.leader_external_id)
        members = [self._require_person(source, external_id) for external_id in record.member_external_ids]
        if leader not in members:
            members.append(leader)
        ref = self.import_dao.get_reference(source, "household", record.external_id)
        if ref:
            household = self.db.get(Household, ref.entity_id)
            household.name = record.name or household.name
            household.notes = record.notes
            household.leader_id = leader.id
            household.people = members
            if record.address:
                self._apply_imported_address(household, record.address)
            self.import_dao.save_reference(source, "household", household.id, record.external_id, self._raw(record))
            return "updated"
        if not record.address:
            raise ImportRowError(ImportProblem.HOUSEHOLD_ADDRESS_REQUIRED)
        address = self._address_from_import(record.address)
        self.db.add(address)
        self.db.flush()
        household = Household(name=record.name, notes=record.notes, leader_id=leader.id, address_id=address.id, people=members)
        self.db.add(household)
        self.db.flush()
        self.import_dao.save_reference(source, "household", household.id, record.external_id, self._raw(record))
        return "created"

    def _address_from_import(self, raw):
        return Address(**normalize_address(raw))

    def _apply_imported_address(self, household, raw):
        parts = normalize_address(raw)
        if household.address is None:
            address = Address(**parts)
            self.db.add(address)
            self.db.flush()
            household.address_id = address.id
            return
        for key, value in parts.items():
            if key in ("latitude", "longitude") and value is None:
                continue
            setattr(household.address, key, value)

    def _upsert_group(self, source, record):
        category_id = None
        if record.category_external_id:
            category_ref = self.import_dao.get_reference(source, "group_category", record.category_external_id)
            if category_ref is None:
                raise ImportRowError(ImportProblem.GROUP_CATEGORY_UNKNOWN)
            category_id = category_ref.entity_id
        ref = self.import_dao.get_reference(source, "group", record.external_id)
        if ref:
            group = self.db.get(Group, ref.entity_id)
            group.name = record.name
            group.description = record.description
            group.category_id = category_id
            group.status = record.status
            self.import_dao.save_reference(source, "group", group.id, record.external_id, self._raw(record))
            return "updated"
        group = Group(
            name=record.name,
            description=record.description,
            category_id=category_id,
            status=record.status or "active",
        )
        self.db.add(group)
        self.db.flush()
        self.import_dao.save_reference(source, "group", group.id, record.external_id, self._raw(record))
        return "created"

    def _upsert_membership(self, source, record):
        person = self._require_person(source, record.person_external_id)
        group_ref = self.import_dao.get_reference(source, "group", record.group_external_id)
        if group_ref is None:
            raise ImportRowError(ImportProblem.GROUP_UNKNOWN)
        external_id = f"{record.group_external_id}:{record.person_external_id}"
        # A membership import must not appoint administrators or invent new positions.
        # Preserve the source title in the import reference for later review.
        role = self.db.query(GroupRole).filter_by(name="Member", is_leader=False).first()
        if role is None:
            role = GroupRole(name="Member",is_leader=False,active=True)
            self.db.add(role)
            self.db.flush()
        ref = self.import_dao.get_reference(source, "group_membership", external_id)
        if ref:
            membership = self.db.get(GroupMembership, ref.entity_id)
            membership.status = record.status
            self.import_dao.save_reference(source, "group_membership", membership.id, external_id, self._raw(record))
            return "updated"
        existing = (
            self.db.query(GroupMembership)
            .filter(GroupMembership.group_id == group_ref.entity_id, GroupMembership.person_id == person.id)
            .first()
        )
        if existing:
            existing.status = record.status
            self.import_dao.save_reference(source, "group_membership", existing.id, external_id, self._raw(record))
            return "updated"
        membership = GroupMembership(
            group_id=group_ref.entity_id,
            person_id=person.id,
            role_id=role.id,
            status=record.status or "active",
            date_joined=datetime.date.today(),
        )
        self.db.add(membership)
        self.db.flush()
        self.import_dao.save_reference(source, "group_membership", membership.id, external_id, self._raw(record))
        return "created"

    def _upsert_custom_value(self, source, record):
        person = self._require_person(source, record.person_external_id)
        field_ref = self.import_dao.get_reference(source, "custom_field", record.field_external_id)
        if field_ref is None:
            raise ImportRowError(ImportProblem.CUSTOM_FIELD_UNKNOWN)
        external_id = f"{record.person_external_id}:{record.field_external_id}"
        existed = self.import_dao.get_reference(source, "custom_field_value", external_id) is not None
        self.custom_field_service.set_values("person", person.id, [CustomFieldValueInput(field_id=field_ref.entity_id, value=record.value)], commit=False)
        value_rows = self.custom_field_service.dao.values_for_entity("person", person.id)
        match = next((row for row in value_rows if row.field_id == field_ref.entity_id), None)
        if match is not None:
            self.import_dao.save_reference(source, "custom_field_value", match.id, external_id, self._raw(record))
        return "updated" if existed else "created"

    def _require_person(self, source, external_id):
        ref = self.import_dao.get_reference(source, "person", external_id)
        if ref is None:
            raise ImportRowError(ImportProblem.PERSON_UNKNOWN)
        person = self.db.get(Person, ref.entity_id)
        if person is None:
            raise ImportRowError(ImportProblem.PERSON_UNKNOWN)
        return person

    def _raw(self, record, only_supplied=False):
        from src.app.imports.models.bundle import ImportCustomFieldValue
        if isinstance(record, ImportCustomFieldValue):
            return {"person_external_id": record.person_external_id, "field_external_id": record.field_external_id}
        return {key: value for key, value in record.model_dump(exclude_unset=only_supplied).items()
                if key.casefold() not in {"password", "security_code", "api_key", "access_token", "refresh_token"}}
