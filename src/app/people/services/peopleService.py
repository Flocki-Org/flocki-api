import datetime
from typing import Union, List

from fastapi import Depends, UploadFile
from fastapi.responses import FileResponse

from fastapi_pagination import Page, Params

from src.app.media.daos.mediaDAO import MediaDAO
from src.app.media.factories.mediaFactory import MediaFactory
from src.app.media.services.mediaService import MediaService, NoMediaItemException
from src.app.people.daos.addressDAO import AddressDAO
from src.app.people.daos.categoryDAO import CategoryDAO, ServiceTypeDAO
from src.app.people.daos.peopleDAO import PeopleDAO
from src.app.people.factories.peopleFactory import PeopleFactory
from src.app.people.models.contacts import RelationshipView
from src.app.people.models.database import models as people_models
from src.app.people.models.people import CreatePerson, UpdatePerson, BasicViewPerson
from src.app.people.models.search import PeopleSearchFilters
from src.app.people.personFields import INVERSE_RELATIONSHIP, writable_person_updates
from src.app.audit.daos.auditDAO import AuditDAO
from src.app.customfields.services.customFieldService import CustomFieldService
from src.app.customfields.validation import CustomFieldValidationError
from src.app.users.models.user import DisplayUser
from src.app.users.services.userService import UserService
from src.app.utils.fileUtils import FileUtils

import uuid

from src.app.people.daos.householdDAO import HouseholdDAO
from src.app.people.services.addressService import NoAddressException
from src.app.people.services.householdUtils import HouseholdUtils
from src.app.utils.DateUtils import DateUtils


class NoPersonException(Exception):
    pass


class NoHouseholdExceptionForPersonCreation(Exception):
    pass


class UnableToRemoveLeaderFromHouseholdException(Exception):
    pass


class DuplicateRelationshipException(Exception):
    pass


class PeopleService:
    def __init__(self, peopleDAO: PeopleDAO = Depends(PeopleDAO), addressDAO: AddressDAO = Depends(AddressDAO),
                 media_DAO: MediaDAO = Depends(MediaDAO),
                 media_service: MediaService = Depends(MediaService),
                 people_factory: PeopleFactory = Depends(PeopleFactory),
                 media_factory: MediaFactory = Depends(MediaFactory),
                 household_DAO: HouseholdDAO = Depends(HouseholdDAO),
                 household_utils: HouseholdUtils = Depends(HouseholdUtils),
                 user_service: UserService = Depends(UserService),
                 category_dao: CategoryDAO = Depends(CategoryDAO),
                 service_type_dao: ServiceTypeDAO = Depends(ServiceTypeDAO),
                 custom_field_service: CustomFieldService = Depends(CustomFieldService),
                 audit_dao: AuditDAO = Depends(AuditDAO)):
        self.peopleDAO = peopleDAO
        self.peopleFactory = people_factory
        self.addressDAO = addressDAO
        self.media_factory = media_factory
        self.media_DAO = media_DAO
        self.media_service = media_service
        self.household_DAO = household_DAO
        self.household_utils = household_utils
        self.user_service = user_service
        self.category_dao = category_dao
        self.service_type_dao = service_type_dao
        self.custom_field_service = custom_field_service
        self.audit_dao = audit_dao

    def get_all(self, params: Params = Params(page=1, size=100), filters: PeopleSearchFilters = None):
        people_response = []
        if filters is not None and not filters.is_empty():
            people_page = self.peopleDAO.search(filters, params)
        else:
            people_page = self.peopleDAO.get_all(params)

        for person in people_page.items:
            people_response.append(
                self.peopleFactory.create_person_from_person_entity(person_entity=person, include_profile_image=True,
                                                                    include_households=True))

        return Page.create(items=people_response, params=params, total=people_page.total)

    def get_by_id(self, id):
        person_entity = self.peopleDAO.get_person_by_id(id)
        if person_entity is None:
            return None
        return self._attach_custom_fields(self.peopleFactory.create_person_from_person_entity(
            person_entity, include_households=True, include_profile_image=True))

    # TODO refactor this code a bit so that the local vs s3 logic can be centralized
    def get_profile_image_by_person_id(self, id):
        person_entity = self.peopleDAO.get_person_by_id(id)
        if person_entity is None:
            raise NoPersonException("No person with that Id")
        person_with_profile_image = self.peopleFactory.create_person_from_person_entity(person_entity, False, True)
        if person_with_profile_image is None:
            return None
        else:
            if person_with_profile_image.profile_image is None:
                return None

            full_profile_image_info = self.media_DAO.get_media_item_by_id(person_with_profile_image.profile_image.id)

            if full_profile_image_info is None:
                return None
            elif full_profile_image_info.store is not None and full_profile_image_info.store == 'local':
                return FileResponse(full_profile_image_info.address)
            elif full_profile_image_info.store is not None and full_profile_image_info.store == 's3':
                return self.media_service.get_media_item_by_id(full_profile_image_info.id)

            return None

    # TODO fis this code for new address int array on person
    def update_person(self, id: int, person: UpdatePerson, actor_user_id=None):
        person_entity = self.peopleDAO.get_person_by_id(id)
        if person_entity is None:
            raise NoPersonException("No person with that Id")
        person.id = person_entity.id
        fields_set = set(person.model_fields_set)
        update_values = writable_person_updates(person)

        household_ids = person.household_ids if "household_ids" in fields_set else None
        self.validate_households(household_ids if "household_ids" in fields_set else person.household_ids)
        self.validate_household_remove_person(person.household_ids, person_entity)
        self.validate_addresses(person.addresses)
        self.validate_image_id(person.profile_image_id)
        self._validate_related_ids(person, fields_set)

        if "social_media_links" in fields_set:
            existing_social_media_links = self.peopleDAO.get_existing_social_media_links(person.id)
            if existing_social_media_links:
                for existing_sml in existing_social_media_links:
                    self.peopleDAO.delete_social_media_link(existing_sml.id)
            for sml in person.model_dump().get("social_media_links", []):
                self.peopleDAO.create_social_media_link(person.id, sml["type"], sml["url"])

        if "addresses" in fields_set:
            existing_people_addresses = self.addressDAO.get_existing_addresses_for_person(person.id)
            if existing_people_addresses is not None:
                for existing_people_address in existing_people_addresses:
                    self.addressDAO.delete_address(existing_people_address.id)
            for address_id in person.addresses:
                address = self.addressDAO.get_address_by_id(address_id)
                self.addressDAO.create_address_linked_to_person(address, person_entity)

        if "emails" in fields_set and hasattr(self.peopleDAO, "replace_emails"):
            self.peopleDAO.replace_emails(person_entity, self._email_rows(person.emails or []))
            if person.emails:
                primary = next((item for item in person.emails if item.is_primary), person.emails[0])
                update_values["email"] = str(primary.email)
            else:
                update_values["email"] = None
        if "phones" in fields_set and hasattr(self.peopleDAO, "replace_phones"):
            self.peopleDAO.replace_phones(person_entity, self._phone_rows(person.phones or []))
            if person.phones:
                primary = next((item for item in person.phones if item.is_primary), person.phones[0])
                if primary.phone_type == "mobile":
                    update_values["mobile_number"] = primary.number
            elif "mobile_number" not in fields_set:
                update_values["mobile_number"] = None
        if "emergency_contacts" in fields_set and hasattr(self.peopleDAO, "replace_emergency_contacts"):
            self.peopleDAO.replace_emergency_contacts(person_entity, self._emergency_rows(person.emergency_contacts or []))
        if "category_ids" in fields_set and hasattr(self.category_dao, "replace_for_person"):
            self.category_dao.replace_for_person(person_entity, person.category_ids or [])
        if "service_type_ids" in fields_set and hasattr(self.service_type_dao, "replace_for_person"):
            self.service_type_dao.replace_for_person(person_entity, person.service_type_ids or [])
        if "custom_fields" in fields_set and hasattr(self.custom_field_service, "set_values"):
            self.custom_field_service.set_values("person", person_entity.id, person.custom_fields or [])

        self._record_status_change(person_entity, update_values, actor_user_id)
        if update_values.get("lifecycle_status") == "archived":
            update_values["archived_at"] = datetime.datetime.now()
        elif "lifecycle_status" in update_values and person_entity.lifecycle_status == "archived":
            update_values["archived_at"] = None

        image_entity = None
        if person.profile_image_id is not None:
            image_entity = self.media_DAO.get_media_item_by_id(person.profile_image_id)

        self._audit("person", person_entity.id, "update", update_values, actor_user_id)
        self.peopleDAO.update_person(person_entity.id, update_values, image_entity)
        if household_ids is not None:
            self.update_households_for_person(household_ids, person_entity)

        return self.get_by_id(id)

    def validate_image_id(self, profile_image_id):
        if profile_image_id is not None:
            image_entity = self.media_DAO.get_media_item_by_id(profile_image_id)
            if image_entity is None:
                raise NoMediaItemException(f"Image with id: {profile_image_id} does not exist")

    def validate_addresses(self, addresses):
        for address_id in addresses:
            address = self.addressDAO.get_address_by_id(address_id)
            if address is None:
                raise NoAddressException(f"Address with id: {address_id} does not exist")

    def update_households_for_person(self, new_household_ids, personToUpdate):
        existing_household_ids = self.household_utils.get_existing_household_ids(personToUpdate)
        household_ids_to_add = self.household_utils.get_household_ids_to_add(existing_household_ids, new_household_ids)
        household_ids_to_remove = self.household_utils.get_household_ids_to_remove(existing_household_ids,
                                                                                   new_household_ids)

        if household_ids_to_add:
            for household_id in household_ids_to_add:
                self.household_DAO.add_person_to_household(self.household_DAO.get_household_by_id(household_id),
                                                           personToUpdate)
        if household_ids_to_remove:
            for household_id in household_ids_to_remove:
                self.household_DAO.remove_person_from_household(self.household_DAO.get_household_by_id(household_id),
                                                                personToUpdate)

    def create_person(self, person: CreatePerson, create_login: Union[bool, None] = False, *, actor_user_id=None):
        self.validate_households(person.household_ids)
        # validate address ids
        self.validate_addresses(person.addresses)
        # validate image id
        self.validate_image_id(person.profile_image_id)

        image_entity = None
        if person.profile_image_id is not None:
            image_entity = self.media_DAO.get_media_item_by_id(person.profile_image_id)
        address_entities = []
        for address_id in person.addresses:
            address_entities.append(self.addressDAO.get_address_by_id(address_id))
        new_person = self.peopleFactory.create_person_entity_from_create_person(person, address_entities)

        if new_person.registered_date is None:
            new_person.registered_date = DateUtils.get_current_datetime()

        created_person = self.peopleDAO.create_person(new_person, image_entity, actor_user_id=actor_user_id)
        if person.household_ids is not None:
            self.add_person_to_households(created_person, person.household_ids)
        self._apply_new_person_links(created_person, person)

        created_user: DisplayUser = None
        if create_login is not None and create_login is True:
            created_user = self.create_login_for_person(created_person)

        return self._attach_custom_fields(self.peopleFactory.create_person_from_person_entity(
            self.peopleDAO.get_person_by_id(created_person.id),
            include_households=True, include_profile_image=True,
            user=created_user))

    def validate_household_remove_person(self, new_household_ids, personToUpdate):
        if new_household_ids is None:
            return
        existing_household_ids = self.household_utils.get_existing_household_ids(personToUpdate)
        household_ids_to_remove = self.household_utils.get_household_ids_to_remove(existing_household_ids,
                                                                                   new_household_ids)
        for (household_id) in household_ids_to_remove:
            household_entity = self.household_DAO.get_household_by_id(household_id)
            if household_entity.leader.id == personToUpdate.id:
                raise UnableToRemoveLeaderFromHouseholdException(
                    f"You cannot remove a leader [id='{personToUpdate.id}'] from a household [id='{household_entity.id}']. You must first assign a new leader to the household.")

    def validate_households(self, household_ids):
        if household_ids is not None:
            for household_id in household_ids:
                household_entity = self.household_DAO.get_household_by_id(household_id)
                if household_entity is None:
                    # TODO if this happens at this stage the person would have already have been created.
                    raise NoHouseholdExceptionForPersonCreation(f"No household with that Id: {household_id}")

    def upload_profile_image(self, id, file: UploadFile):
        personToUpdate = self.peopleDAO.get_person_by_id(id)
        if personToUpdate is None:
            raise NoPersonException(
                "No person with that Id")  # HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")
        if file is not None:
            FileUtils.use_jpg_content_type(file)  # TODO this is a bit of hack to make sure the extension is .jpg and not .jpe
            filename = str(personToUpdate.id) + '_' + str(uuid.uuid4()) + "." + FileUtils.get_file_extension(file)
            description = f"Profile image for user: {personToUpdate.first_name}  {personToUpdate.last_name}  with ID: {personToUpdate.id}"
            image_entity = self.media_service.upload_image(file, filename, description)
            self.peopleDAO.add_person_image(personToUpdate, image_entity)
            return self.media_factory.create_media_item_from_media_item_entity(image_entity)

    def get_profile_images_by_person_id(self, id):
        person_entity = self.peopleDAO.get_person_by_id(id)
        if person_entity is None:
            raise NoPersonException("No person with that Id")
        return self.peopleFactory.create_profile_image_list_from_entity_list(person_entity.profile_images)

    # I would have prefered adding this method to the household service, and make each service only dependent on it's own DAO,
    # but I couldn't get it to work due to circular dependencies.
    def add_person_to_households(self, person, household_entity_ids):
        # household_entity_ids should have been validated by now.
        for household_id in household_entity_ids:
            household_entity = self.household_DAO.get_household_by_id(household_id)
            self.household_DAO.add_person_to_household(household_entity, person)

    def remove_person_from_households(self, person, household_entity_ids):
        # household_entity_ids should have been validated by now.
        for household_id in household_entity_ids:
            household_entity = self.household_DAO.get_household_by_id(household_id)
            self.household_DAO.remove_person_from_household(household_entity, person)

    def find_people_by_email_or_first_and_last_name(self, email, first_name, last_name):
        email = email if email is not None else ''
        first_name = first_name if first_name is not None else ''
        last_name = last_name if last_name is not None else ''
        people = self.peopleDAO.find_people_by_email_or_first_name_and_last_name(email, first_name, last_name)
        people_list_response = []
        for person in people:
            person_response = self.peopleFactory.create_person_from_person_entity(person, include_households=False,
                                                                                  include_profile_image=True)
            # remove household field from person_response because it is not needed in this context
            people_list_response.append(person_response.model_dump(exclude={'households'}))

        return people_list_response

    def create_login_for_person(self, created_person) -> DisplayUser:
        try:
            return self.user_service.create_user_from_person(created_person)
        except:
            # TODO log warning and somehow include warning to the frontend.
            return None;

        return self.peopleFactory.create_person_from_person_entity(person_entity, include_households=True,
                                                                   include_profile_image=True)

    def report(self, kind: str, days: int = 30):
        people = self.peopleDAO.find_by_report(kind, days)
        return [
            self.peopleFactory.create_person_from_person_entity(person, include_households=False, include_profile_image=True)
            for person in people
        ]

    def archive_person(self, person_id, reason=None, actor_user_id=None):
        return self._set_lifecycle(person_id, "archived", reason, actor_user_id, archive=True)

    def restore_person(self, person_id, actor_user_id=None):
        person = self.peopleDAO.get_person_by_id(person_id)
        if person is None:
            raise NoPersonException("No person with that Id")
        restored = "member"
        if hasattr(self.peopleDAO, "status_history"):
            for row in self.peopleDAO.status_history(person_id):
                if row.field_name == "lifecycle_status" and row.previous_value and row.previous_value != "archived":
                    restored = row.previous_value
                    break
        return self._set_lifecycle(person_id, restored, None, actor_user_id, archive=False)

    def _set_lifecycle(self, person_id, status, reason, actor_user_id, archive):
        person = self.peopleDAO.get_person_by_id(person_id)
        if person is None:
            raise NoPersonException("No person with that Id")
        previous = person.lifecycle_status
        person.lifecycle_status = status
        person.archived_at = datetime.datetime.now() if archive else None
        if hasattr(self.peopleDAO, "add_status_history"):
            self.peopleDAO.add_status_history(person_id, "lifecycle_status", previous, status, reason, actor_user_id)
        self._audit("person", person_id, "archive" if archive else "restore", {"lifecycle_status": status}, actor_user_id)
        self.peopleDAO.db.commit()
        return self.get_by_id(person_id)

    def relationships(self, person_id):
        if self.peopleDAO.get_person_by_id(person_id) is None:
            raise NoPersonException("No person with that Id")
        views = []
        for row in self.peopleDAO.list_relationships(person_id):
            outgoing = row.person_id == person_id
            related = row.related_person if outgoing else row.person
            relationship_type = row.relationship_type if outgoing else INVERSE_RELATIONSHIP.get(row.relationship_type, "other")
            views.append(RelationshipView(
                id=row.id,
                person_id=person_id,
                related_person_id=related.id if related is not None else (row.related_person_id if outgoing else row.person_id),
                relationship_type=relationship_type,
                direction="outgoing" if outgoing else "incoming",
                notes=row.notes,
                related_first_name=getattr(related, "first_name", None),
                related_last_name=getattr(related, "last_name", None),
            ))
        return views

    def add_relationship(self, person_id, related_person_id, relationship_type, notes=None, actor_user_id=None):
        if person_id == related_person_id:
            raise DuplicateRelationshipException("A person cannot be related to themselves")
        if self.peopleDAO.get_person_by_id(person_id) is None or self.peopleDAO.get_person_by_id(related_person_id) is None:
            raise NoPersonException("Both people must exist")
        inverse = INVERSE_RELATIONSHIP.get(relationship_type, "other")
        if self.peopleDAO.find_relationship(person_id, related_person_id, relationship_type, inverse):
            raise DuplicateRelationshipException("That relationship already exists")
        created = self.peopleDAO.add_relationship(people_models.PersonRelationship(
            person_id=person_id,
            related_person_id=related_person_id,
            relationship_type=relationship_type,
            notes=notes,
        ))
        self._audit("person_relationship", created.id, "create", {
            "person_id": person_id,
            "related_person_id": related_person_id,
            "relationship_type": relationship_type,
        }, actor_user_id)
        self.peopleDAO.db.commit()
        return created

    def delete_relationship(self, person_id, relationship_id):
        row = self.peopleDAO.get_relationship(relationship_id)
        if row is None or person_id not in {row.person_id, row.related_person_id}:
            raise NoPersonException("Relationship does not exist")
        self.peopleDAO.delete_relationship(row)

    def _attach_custom_fields(self, person):
        if person is None or not hasattr(self.custom_field_service, "values_for"):
            return person
        person.custom_fields = self.custom_field_service.values_for("person", person.id)
        return person

    def _apply_new_person_links(self, created_person, person: CreatePerson):
        if person.category_ids and hasattr(self.category_dao, "replace_for_person"):
            self._ensure_categories(person.category_ids)
            self.category_dao.replace_for_person(created_person, person.category_ids)
            self.peopleDAO.db.commit()
        if person.service_type_ids and hasattr(self.service_type_dao, "replace_for_person"):
            self.service_type_dao.replace_for_person(created_person, person.service_type_ids)
            self.peopleDAO.db.commit()
        if person.custom_fields and hasattr(self.custom_field_service, "set_values"):
            self.custom_field_service.set_values("person", created_person.id, person.custom_fields)

    def _validate_related_ids(self, person, fields_set):
        if "category_ids" in fields_set:
            self._ensure_categories(person.category_ids or [])
        if "service_type_ids" in fields_set and hasattr(self.service_type_dao, "get"):
            for service_type_id in person.service_type_ids or []:
                if self.service_type_dao.get(service_type_id) is None:
                    raise NoPersonException(f"Service type {service_type_id} does not exist")

    def _ensure_categories(self, category_ids):
        if not hasattr(self.category_dao, "get"):
            return
        for category_id in category_ids:
            if self.category_dao.get(category_id) is None:
                from src.app.people.services.categoryService import NoCategoryException
                raise NoCategoryException(f"People category {category_id} does not exist")

    def _record_status_change(self, person_entity, update_values, actor_user_id):
        if not hasattr(self.peopleDAO, "add_status_history"):
            return
        for field_name in ("lifecycle_status", "membership_status"):
            if field_name in update_values and update_values[field_name] != getattr(person_entity, field_name):
                self.peopleDAO.add_status_history(
                    person_entity.id,
                    field_name,
                    getattr(person_entity, field_name),
                    update_values[field_name],
                    actor_user_id=actor_user_id,
                )

    def _audit(self, entity_type, entity_id, action, summary, actor_user_id):
        if hasattr(self.audit_dao, "record"):
            self.audit_dao.record(entity_type, entity_id, action, summary, actor_user_id)

    def _email_rows(self, emails):
        rows = [people_models.PersonEmail(email=str(item.email), is_primary=item.is_primary, label=item.label) for item in emails]
        self._mark_one_primary(rows)
        return rows

    def _phone_rows(self, phones):
        rows = [
            people_models.PersonPhone(number=item.number, phone_type=item.phone_type or "mobile", is_primary=item.is_primary, label=item.label)
            for item in phones
        ]
        self._mark_one_primary(rows)
        return rows

    def _emergency_rows(self, contacts):
        return [
            people_models.EmergencyContact(
                name=item.name,
                relationship_label=item.relationship_label,
                phone=item.phone,
                email=str(item.email) if item.email else None,
                notes=item.notes,
            )
            for item in contacts
        ]

    def _mark_one_primary(self, rows):
        if not rows:
            return
        primaries = [row for row in rows if row.is_primary]
        if not primaries:
            rows[0].is_primary = True
        else:
            for extra in primaries[1:]:
                extra.is_primary = False

    def find_people_with_birthday_before_given_date(self, date: datetime.date):
        people = self.peopleDAO.find_people_with_birthday_before_given_date(date)
        people_list_response = []
        for person in people:
            person_response = self.peopleFactory.create_person_from_person_entity(person, include_households=False,
                                                                                  include_profile_image=True)
            people_list_response.append(person_response)

        return people_list_response

    def find_people_with_anniversary_before_given_date(self, date: datetime.date):
        people = self.peopleDAO.find_people_with_anniversary_before_given_date(date)
        people_list_response = []
        for person in people:
            person_response = self.peopleFactory.create_person_from_person_entity(person, include_households=False,
                                                                                  include_profile_image=True)
            people_list_response.append(person_response)

        return people_list_response

    def find_people_with_name_or_surname_starting_with(self, name, surname) -> List[BasicViewPerson]:
        people = self.peopleDAO.find_people_with_name_or_surname_starting_with(name, surname)
        people_list_response = []
        for person in people:
            person_response = self.peopleFactory.create_basic_person_view_from_person_entity(person,
                                                                                             include_profile_image=True)
            people_list_response.append(person_response)

        return people_list_response
