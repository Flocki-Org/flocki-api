from src.app.database import get_db
from pydantic import BaseModel, Field
from sqlalchemy import select
from src.app.people.models.database.models import PersonStatusHistory
from src.app.people.services.personMerge import MERGE_HISTORY_FIELD, PersonMerge
from src.app.people.models.people import CreateAddress, ViewAddress
from src.app.people.models.database.models import Address, PeopleAddress
from src.app.people.factories.addressFactory import AddressFactory

from src.app.access.people_privacy import DirectoryRoute, check_private_write
from src.app.access.service import is_superadmin, lock_access_changes, protect_last_superadmin_person
import datetime

from fastapi import status, Depends, HTTPException, UploadFile

from fastapi_pagination import Params, Page

from ..services.addressService import NoAddressException
from ..services.peopleService import PeopleService, NoPersonException, NoHouseholdExceptionForPersonCreation, \
    UnableToRemoveLeaderFromHouseholdException, DuplicateRelationshipException
from ...media.models.media import ViewMediaItem
from ...media.services.mediaService import NoMediaItemException
from ...groups.services.groupService import GroupService
from ...people.models.contacts import RelationshipInput, RelationshipView, StatusHistoryView
from ...people.models.people import CreatePerson, FullViewPerson, UpdatePerson, BasicViewPerson
from ...people.routers.catalogue import build_people_filters
from ...people.services.categoryService import NoCategoryException
from fastapi import APIRouter
from typing import List, Union
from ...users.models.user import User
from ...users.routers.login import get_current_user

router = APIRouter(tags=['People'], route_class=DirectoryRoute)


@router.get('/people', response_model=Page[FullViewPerson])
def get_people(page: int = 1, page_size: int = 10,
               filters=Depends(build_people_filters),
               people_service: PeopleService = Depends(PeopleService),
               current_user: User = Depends(get_current_user)):
    params: Params = Params(page=page, size=page_size)
    people_response = people_service.get_all(params, filters)
    return people_response


@router.get('/people/with_name_or_surname', name="Find People By Name or Surname Starting With",
            response_model=List[BasicViewPerson])
def find_people_with_name_or_surname_starting_with(name: Union[str, None] = None, surname: Union[str, None] = None,
                                                   people_service: PeopleService = Depends(PeopleService),
                                                   current_user: User = Depends(get_current_user)):
    return people_service.find_people_with_name_or_surname_starting_with(name, surname)


# find people by email or first name and last name
@router.get('/people/find_by_email_or_names', name="Find People By Email or (First and Last Name)")
def find_by_email_or_names(email: Union[str, None] = None, first_name: Union[str, None] = None,
                           last_name: Union[str, None] = None,
                           people_service: PeopleService = Depends(PeopleService),
                           current_user: User = Depends(get_current_user)):
    return people_service.find_people_by_email_or_first_and_last_name(email, first_name, last_name)


@router.get('/people/{id}', response_model=FullViewPerson)
def get_person(id: int, people_service: PeopleService = Depends(PeopleService),
               current_user: User = Depends(get_current_user)):
    person_response = people_service.get_by_id(id)
    if person_response is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")

    return person_response


@router.put('/people/', response_model=FullViewPerson)
def update_person(id: int, person: UpdatePerson, people_service: PeopleService = Depends(PeopleService),
                  current_user: User = Depends(get_current_user)):
    check_private_write(people_service.peopleDAO.db, current_user, person)
    try:
        person_response = people_service.update_person(id, person)
        if person_response is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")
        return person_response
    except NoPersonException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")
    except (NoHouseholdExceptionForPersonCreation, UnableToRemoveLeaderFromHouseholdException, NoAddressException,
            NoMediaItemException, NoCategoryException) as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=e.args[0])


@router.put('/people/profile_image', response_model=ViewMediaItem)
def update_person_with_profile_image(id: int, file: UploadFile, people_service: PeopleService = Depends(PeopleService),
                                     current_user: User = Depends(get_current_user)):
    try:
        person_response = people_service.upload_profile_image(id, file)
        if person_response is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")
        return person_response
    except NoPersonException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")
    except NoHouseholdExceptionForPersonCreation as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=e.args[0])


@router.put('/people/{person_id}', response_model=FullViewPerson)
@router.patch('/people/{person_id}', response_model=FullViewPerson)
def update_person_by_path(person_id: int, person: UpdatePerson, people_service: PeopleService = Depends(PeopleService),
                          current_user: User = Depends(get_current_user)):
    return update_person(person_id, person, people_service, current_user)


class PersonMergeSelection(BaseModel):
    survivor_id: int = Field(gt=0)
    archived_id: int = Field(gt=0)


class PersonMergeChoices(BaseModel):
    fields: dict[str, str] = Field(default_factory=dict)
    custom_fields: dict[str, str] = Field(default_factory=dict)
    social_links: dict[str, int] = Field(default_factory=dict)
    primary_email_id: int | None = Field(default=None, gt=0)
    primary_phone_id: int | None = Field(default=None, gt=0)
    primary_address_id: int | None = Field(default=None, gt=0)
    photo_ids: list[int] | None = None


class PersonMergeConfirmation(PersonMergeSelection):
    token: str = Field(pattern=r"^[0-9a-f]{64}$")
    choices: PersonMergeChoices = Field(default_factory=PersonMergeChoices)


@router.post("/people/merge/preview")
def preview_person_merge(selection: PersonMergeSelection, db=Depends(get_db),
                         current_user: User = Depends(get_current_user)):
    return PersonMerge(db).preview(selection.survivor_id, selection.archived_id)


@router.post("/people/merge")
def apply_person_merge(selection: PersonMergeConfirmation, db=Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    lock_access_changes(db)
    if not is_superadmin(db, current_user.person_id):
        raise HTTPException(403, "Superadmin access required")
    return PersonMerge(db).apply(
        selection.survivor_id, selection.archived_id, selection.token, selection.choices, current_user.user_id,
    )


@router.post('/people/{person_id}/archive', response_model=FullViewPerson)
def archive_person(person_id: int, reason: Union[str, None] = None, people_service: PeopleService = Depends(PeopleService),
                   current_user: User = Depends(get_current_user)):
    lock_access_changes(people_service.peopleDAO.db)
    protect_last_superadmin_person(people_service.peopleDAO.db, person_id)
    try:
        return people_service.archive_person(person_id, reason, getattr(current_user, "user_id", None))
    except NoPersonException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")


@router.post('/people/{person_id}/restore', response_model=FullViewPerson)
def restore_person(person_id: int, people_service: PeopleService = Depends(PeopleService),
                   current_user: User = Depends(get_current_user)):
    db = people_service.peopleDAO.db
    lock_access_changes(db)
    if db.scalar(select(PersonStatusHistory.id).where(
        PersonStatusHistory.person_id == person_id,
        PersonStatusHistory.field_name == MERGE_HISTORY_FIELD,
    ).limit(1)):
        raise HTTPException(409, "This profile was merged and cannot be restored as a separate record.")
    try:
        return people_service.restore_person(person_id, getattr(current_user, "id", None))
    except NoPersonException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")


@router.get('/people/{person_id}/relationships', response_model=List[RelationshipView])
def list_relationships(person_id: int, people_service: PeopleService = Depends(PeopleService),
                       current_user: User = Depends(get_current_user)):
    try:
        return people_service.relationships(person_id)
    except NoPersonException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")


@router.post('/people/{person_id}/relationships', status_code=status.HTTP_201_CREATED, response_model=List[RelationshipView])
def add_relationship(person_id: int, payload: RelationshipInput, people_service: PeopleService = Depends(PeopleService),
                     current_user: User = Depends(get_current_user)):
    try:
        people_service.add_relationship(
            person_id, payload.related_person_id, payload.relationship_type, payload.notes,
            getattr(current_user, "id", None),
        )
        return people_service.relationships(person_id)
    except DuplicateRelationshipException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete('/people/{person_id}/relationships/{relationship_id}', status_code=status.HTTP_204_NO_CONTENT)
def delete_relationship(person_id: int, relationship_id: int, people_service: PeopleService = Depends(PeopleService),
                        current_user: User = Depends(get_current_user)):
    try:
        people_service.delete_relationship(person_id, relationship_id)
    except NoPersonException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Relationship does not exist")


@router.get('/people/{person_id}/status-history', response_model=List[StatusHistoryView])
def status_history(person_id: int, people_service: PeopleService = Depends(PeopleService),
                   current_user: User = Depends(get_current_user)):
    if people_service.get_by_id(person_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")
    return [
        StatusHistoryView(
            id=row.id,
            field_name=row.field_name,
            previous_value=row.previous_value,
            new_value=row.new_value,
            reason=row.reason,
            changed_at=row.changed_at.isoformat() if row.changed_at else None,
            changed_by_user_id=row.changed_by_user_id,
        )
        for row in people_service.peopleDAO.status_history(person_id)
    ]


@router.get('/people/{person_id}/groups')
def person_groups(person_id: int, group_service: GroupService = Depends(GroupService),
                  current_user: User = Depends(get_current_user)):
    try:
        return group_service.groups_for_person(person_id)
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get('/people/{id}/profile_image')
def get_person_profile_image(id: int, people_service: PeopleService = Depends(PeopleService)):
    try:
        profile_image_response = people_service.get_profile_image_by_person_id(id)
        if profile_image_response is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No profile image")

        profile_image_response.headers['cache-control'] = 'public, max-age=31536000, immutable'
        return profile_image_response
    except NoPersonException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")


@router.get('/people/{id}/profile_images', response_model=List[ViewMediaItem])
def get_person_profile_images(id: int, people_service: PeopleService = Depends(PeopleService),
                              current_user: User = Depends(get_current_user)):
    try:
        profile_image_responses = people_service.get_profile_images_by_person_id(id)
        if profile_image_responses is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No profile media")

        return profile_image_responses
    except NoPersonException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")


@router.post('/people/add_people_from_spreadsheet', response_model=List[ViewMediaItem])
def add_people_from_spreadsheet(file: UploadFile, people_service: PeopleService = Depends(PeopleService),
                                current_user: User = Depends(get_current_user)):
    try:
        people_response = people_service.add_people_from_spreadsheet(file)
        return people_response
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Error uploading spreadsheet")


@router.post('/people', status_code=status.HTTP_201_CREATED, response_model=FullViewPerson)
def add_person(create_login: Union[bool, None], person: CreatePerson,
               people_service: PeopleService = Depends(PeopleService),
               current_user=Depends(get_current_user)):
    if create_login:
        raise HTTPException(status_code=409, detail="Invite this person from Users & Access after creating their record")
    check_private_write(people_service.peopleDAO.db, current_user, person)
    try:
        return people_service.create_person(person, create_login, actor_user_id=current_user.user_id)
    except (NoHouseholdExceptionForPersonCreation, UnableToRemoveLeaderFromHouseholdException, NoAddressException,
            NoMediaItemException) as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=e.args[0])


@router.get('/peope/with_birthday_before', name="Get people with birthdays before date")
def find_people_with_birthday_before_given_date(date: datetime.date,
                                                people_service: PeopleService = Depends(PeopleService),
                                                current_user: User = Depends(get_current_user)):
    return people_service.find_people_with_birthday_before_given_date(date)


@router.get('/peope/with_anniversary_before', name="Get people with anniversaries before date")
def find_people_with_anniversary_before_given_date(date: datetime.date,
                                                   people_service: PeopleService = Depends(PeopleService),
                                                   current_user: User = Depends(get_current_user)):
    return people_service.find_people_with_anniversary_before_given_date(date)


def _home_address_subject(db, actor, person_id, permission, *, lock=False):
    from sqlalchemy import select
    from src.app.access.group_scope import study_people
    from src.app.access.service import scopes_for
    from src.app.people.models.database.models import Person

    if ("global" not in scopes_for(db, actor.person_id, permission, user_id=actor.user_id)
            and person_id not in study_people(db, actor.person_id)):
        raise HTTPException(403, "Address permission required for this person")
    query = select(Person).where(Person.id == person_id)
    person = db.scalar(query.with_for_update() if lock else query)
    if person is None:
        raise HTTPException(404, "Person not found")
    return person


def _personal_home(db, person_id):
    return db.query(PeopleAddress).join(Address).filter(
        PeopleAddress.person_id == person_id, Address.type == "home"
    ).order_by(PeopleAddress.id).first()


@router.get("/people/{person_id}/home-address", response_model=ViewAddress | None)
def home_address(person_id: int, db=Depends(get_db), actor=Depends(get_current_user)):
    person = _home_address_subject(db, actor, person_id, "addresses.view")
    link = _personal_home(db, person.id)
    if link:
        return AddressFactory().create_address_from_address_entity(link.address)
    for household in sorted(person.households, key=lambda row: row.id):
        if household.address:
            return AddressFactory().create_address_from_address_entity(household.address)
    return None


@router.put("/people/{person_id}/home-address", status_code=204)
def set_home_address(person_id: int, payload: CreateAddress, db=Depends(get_db), actor=Depends(get_current_user)):
    person = _home_address_subject(db, actor, person_id, "addresses.edit", lock=True)
    if not payload.country.strip() or not any(field.strip() for field in (payload.street, payload.suburb, payload.city)):
        raise HTTPException(422, "Enter a country and a street, suburb or city")
    # Replace this person's link atomically. A shared address may belong to another household.
    address = AddressFactory().create_address_entity_from_address(payload)
    address.type = "home"
    link = _personal_home(db, person.id)
    if link is None:
        link = PeopleAddress(person_id=person.id)
        db.add(link)
    link.address = address
    db.commit()
