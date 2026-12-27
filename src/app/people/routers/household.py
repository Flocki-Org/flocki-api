from fastapi import status, Depends, HTTPException, UploadFile, Query
from fastapi_pagination import Page, Params

from ..models.household import CreateHousehold, ViewHousehold, UpdateHousehold
from fastapi import APIRouter
from typing import Annotated, List, Union

from ..models.people import BasicViewPerson
from ..services.householdService import HouseholdService, NoHouseholdException, HouseholdMembershipException, LeaderMustBeMemberOfHouseholdException
from ..services.peopleService import NoPersonException, UnableToRemoveLeaderFromHouseholdException
from ...media.models.media import ViewMediaItem
from ...media.services.mediaService import NoMediaItemException
from ...users.models.user import User
from ...users.routers.login import get_current_user

from src.app.access.people_privacy import DirectoryRoute
from src.app.access.service import require_global

router = APIRouter(tags=['Household'], route_class=DirectoryRoute)

@router.get('/households', response_model=Page[ViewHousehold])
def get_households(page: int = 1, page_size: int = 10,
                   household_service: HouseholdService = Depends(HouseholdService),
                   current_user: User = Depends(get_current_user),
                   search: Annotated[str, Query(max_length=150)] = "",
                   member_count: Annotated[int | None, Query(ge=1, le=5, description="5 includes larger households")] = None):
    params: Params = Params(page=page, size=page_size)
    filters = {}
    if search.strip():
        filters["search"] = search
    if member_count:
        filters["member_count"] = member_count
    return household_service.get_all_households(params=params, **filters)

# get list of people that can be added to this household (excludes list of people already in the household,
# and sorts the list by last name, but prioritizes people with the same last name of the existing household
# with the household id as a parameter)
@router.get('/households/people', response_model=List[BasicViewPerson])
def get_people_not_in_household(household_id: int = Query(None, description="id of the household"),
                                name: Union[str, None] = None, surname: Union[str, None] = None,
                                household_service: HouseholdService = Depends(HouseholdService),
                                current_user: User = Depends(get_current_user)):
    try:
        people_response = household_service.get_people_not_in_household(household_id, name, surname)
        return people_response
    except NoHouseholdException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")


@router.get('/households/{id}', response_model=ViewHousehold)
def get_household(id: int, household_service: HouseholdService = Depends(HouseholdService), current_user: User = Depends(get_current_user)):
    try:
        return household_service.get_household_by_id(id)
    except NoHouseholdException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")

#adds a household to the DB
@router.post('/households', status_code = status.HTTP_201_CREATED, response_model=ViewHousehold)
def add_household(household: CreateHousehold, household_service: HouseholdService = Depends(HouseholdService), current_user: User = Depends(get_current_user)):
    #add household entity to database
    try:
        if "address_id" in household.model_fields_set:
            require_global(household_service.household_DAO.db, current_user.person_id, "addresses.edit", user_id=current_user.user_id)
        return household_service.add_household(household)
    except NoPersonException as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=e.args[0])
    except NoMediaItemException as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=e.args[0])

@router.put('/households', response_model=ViewHousehold)
def update_household(id: int, household: UpdateHousehold, household_service: HouseholdService = Depends(HouseholdService), current_user: User = Depends(get_current_user)):
    try:
        if "address_id" in household.model_fields_set:
            require_global(household_service.household_DAO.db, current_user.person_id, "addresses.edit", user_id=current_user.user_id)
        return household_service.update_household(id, household)
    except NoHouseholdException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")
    except NoPersonException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Person with that id does not exist")


@router.post('/households/{household_id}/members', response_model=ViewHousehold)
def add_household_member(household_id: int, person_id: int, household_service: HouseholdService = Depends(HouseholdService),
                         current_user: User = Depends(get_current_user)):
    try:
        return household_service.add_member(household_id, person_id)
    except NoHouseholdException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except HouseholdMembershipException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.delete('/households/{household_id}/members/{person_id}', response_model=ViewHousehold)
def remove_household_member(household_id: int, person_id: int, household_service: HouseholdService = Depends(HouseholdService),
                            current_user: User = Depends(get_current_user)):
    try:
        return household_service.remove_member(household_id, person_id)
    except NoHouseholdException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")
    except UnableToRemoveLeaderFromHouseholdException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put('/households/{household_id}/leader', response_model=ViewHousehold)
def set_household_leader(household_id: int, person_id: int, household_service: HouseholdService = Depends(HouseholdService),
                         current_user: User = Depends(get_current_user)):
    try:
        return household_service.set_leader(household_id, person_id)
    except NoHouseholdException:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")
    except LeaderMustBeMemberOfHouseholdException as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))

@router.get('/households/{id}/household_image')
def get_household_image(id: int, household_service: HouseholdService = Depends(HouseholdService)):
    try:
        household_image_response = household_service.get_household_image_by_household_id(id)
        if household_image_response is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No profile image")

        return household_image_response
    except NoHouseholdException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")

@router.get('/households/{id}/profile_images', response_model=List[ViewMediaItem])
def get_household_images(id: int, household_service: HouseholdService = Depends(HouseholdService),
                current_user: User = Depends(get_current_user)):
    try:
        household_image_responses = household_service.get_household_images_by_household_id(id)
        if household_image_responses is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No household media")

        return household_image_responses
    except NoHouseholdException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")


@router.put('/households/household_image', response_model=ViewMediaItem)
def update_household_with_image(id: int, file: UploadFile, household_service: HouseholdService = Depends(HouseholdService),
                  current_user: User = Depends(get_current_user)):
    try:
        household_response = household_service.upload_household_image(id, file)
        if household_response is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="No household media")
        return household_response
    except NoHouseholdException as e:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Household with that id does not exist")
