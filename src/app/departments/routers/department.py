from typing import List

from fastapi import APIRouter, Depends, HTTPException, status

from src.app.departments.ministry_types import BIBLE_STUDY
from src.app.departments.services.departmentService import (
    DepartmentCycleException,
    DepartmentGroupInput,
    DepartmentInUseException,
    DepartmentInput,
    DepartmentPersonInput,
    DepartmentService,
    DepartmentUpdate,
    DepartmentView,
    MinistryEventTypesInput,
    MinistryEventTypeView,
    NoDepartmentException,
    PersonMinistryInvolvement,
)
from src.app.people.services.peopleService import NoPersonException
from src.app.users.models.user import User
from src.app.users.routers.login import get_current_user

router = APIRouter(tags=["Departments"])


@router.get("/departments", response_model=List[DepartmentView])
def list_departments(include_inactive: bool = False, service: DepartmentService = Depends(DepartmentService),
                     current_user: User = Depends(get_current_user)):
    return service.list_departments(include_inactive)


@router.post("/departments", status_code=status.HTTP_201_CREATED, response_model=DepartmentView)
def create_department(payload: DepartmentInput, service: DepartmentService = Depends(DepartmentService),
                      current_user: User = Depends(get_current_user)):
    try:
        if payload.show_in_main_menu is not None:
            from src.app.access.service import is_superadmin
            if not is_superadmin(service.department_dao.db, current_user.person_id):
                raise HTTPException(403, "Only a Superadmin may pin a ministry")
        if payload.leader_person_id:
            from src.app.access.service import require_global
            require_global(service.department_dao.db, current_user.person_id, "departments.assign_leaders", user_id=current_user.user_id)
        return service.create(payload, actor=current_user) if payload.apply_role_defaults else service.create(payload)
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except DepartmentInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except (NoDepartmentException, DepartmentCycleException) as exc:
        code = status.HTTP_400_BAD_REQUEST if isinstance(exc, DepartmentCycleException) else status.HTTP_404_NOT_FOUND
        raise HTTPException(status_code=code, detail=str(exc))


@router.get("/departments/types")
def department_types(service: DepartmentService = Depends(DepartmentService),
                     current_user: User = Depends(get_current_user)):
    return service.type_choices()


@router.get("/departments/{department_id}", response_model=DepartmentView)
def get_department(department_id: int, service: DepartmentService = Depends(DepartmentService),
                   current_user: User = Depends(get_current_user)):
    try:
        return service.get(department_id)
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put("/departments/{department_id}", response_model=DepartmentView)
def update_department(department_id: int, payload: DepartmentUpdate, service: DepartmentService = Depends(DepartmentService),
                      current_user: User = Depends(get_current_user)):
    try:
        if "show_in_main_menu" in payload.model_fields_set:
            from src.app.access.service import is_superadmin
            if not is_superadmin(service.department_dao.db, current_user.person_id):
                raise HTTPException(403, "Only a Superadmin may pin a ministry")
            if payload.show_in_main_menu is None:
                raise HTTPException(422, "Choose whether to pin this ministry")
        return service.update(department_id, payload)
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except DepartmentInUseException as exc:
        raise HTTPException(409, str(exc))
    except DepartmentCycleException as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.delete("/departments/{department_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_department(department_id: int, service: DepartmentService = Depends(DepartmentService),
                      current_user: User = Depends(get_current_user)):
    try:
        service.delete(department_id)
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except DepartmentInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))


@router.get("/departments/{department_id}/event-types", response_model=List[MinistryEventTypeView])
def ministry_event_types(department_id: int, service: DepartmentService = Depends(DepartmentService),
                         current_user: User = Depends(get_current_user)):
    try:
        return service.event_types(department_id)
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.put("/departments/{department_id}/event-types", response_model=List[MinistryEventTypeView])
def set_ministry_event_types(department_id: int, payload: MinistryEventTypesInput,
                             service: DepartmentService = Depends(DepartmentService),
                             current_user: User = Depends(get_current_user)):
    try:
        return service.set_event_types(department_id, payload)
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/departments/{department_id}/people", response_model=DepartmentView)
def add_department_person(department_id: int, payload: DepartmentPersonInput,
                          service: DepartmentService = Depends(DepartmentService),
                          current_user: User = Depends(get_current_user)):
    try:
        return service.add_person(department_id, payload)
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except DepartmentInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/departments/{department_id}/people/{person_id}", response_model=DepartmentView)
def remove_department_person(department_id: int, person_id: int, service: DepartmentService = Depends(DepartmentService),
                             current_user: User = Depends(get_current_user)):
    try:
        return service.remove_person(department_id, person_id)
    except (NoPersonException, NoDepartmentException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/departments/{department_id}/leaders", response_model=DepartmentView)
def add_ministry_leader(department_id: int, payload: DepartmentPersonInput,
                        service: DepartmentService = Depends(DepartmentService),
                        current_user: User = Depends(get_current_user)):
    try:
        return service.add_leader(department_id, payload)
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except DepartmentInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/departments/{department_id}/leaders/{person_id}", response_model=DepartmentView)
def remove_ministry_leader(department_id: int, person_id: int, service: DepartmentService = Depends(DepartmentService),
                           current_user: User = Depends(get_current_user)):
    try:
        return service.remove_leader(department_id, person_id)
    except (NoPersonException, NoDepartmentException) as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.get("/people/{person_id}/ministries", response_model=PersonMinistryInvolvement)
def person_ministries(person_id: int, service: DepartmentService = Depends(DepartmentService),
                      current_user: User = Depends(get_current_user)):
    try:
        return service.ministries_for_person(person_id)
    except NoPersonException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.post("/departments/{department_id}/groups", response_model=DepartmentView)
def add_department_group(department_id: int, payload: DepartmentGroupInput,
                         service: DepartmentService = Depends(DepartmentService),
                         current_user: User = Depends(get_current_user)):
    try:
        if payload.group_id and service._require(department_id).ministry_key == BIBLE_STUDY:
            from src.app.access.service import require_global
            require_global(service.department_dao.db, current_user.person_id, "groups.assign_leaders", user_id=current_user.user_id)
        return service.add_group(department_id, payload)
    except DepartmentInUseException as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))


@router.delete("/departments/{department_id}/groups/{group_id}", response_model=DepartmentView)
def remove_department_group(department_id: int, group_id: int, service: DepartmentService = Depends(DepartmentService),
                            current_user: User = Depends(get_current_user)):
    try:
        return service.remove_group(department_id, group_id)
    except NoDepartmentException as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
