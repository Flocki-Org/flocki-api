from fastapi import APIRouter, Depends, HTTPException
from fastapi_pagination import Page, Params

from src.app.users.models.login import TokenData
from src.app.users.models.user import DisplayUser
from src.app.users.services.userService import NoUserException, UserService
from .login import get_current_user


router = APIRouter(tags=["Users"])


def _can_view(user_service: UserService, actor: TokenData):
    from src.app.access.service import require_global

    require_global(user_service.user_DAO.db, actor.person_id, "users.view", user_id=actor.user_id)


@router.get("/users", response_model=Page[DisplayUser])
def get_users(page: int = 1, page_size: int = 100, user_service: UserService = Depends(UserService), actor: TokenData = Depends(get_current_user)):
    _can_view(user_service, actor)
    return user_service.get_all_users(Params(page=page, size=page_size))


@router.get("/users/{id}", response_model=DisplayUser)
def get_user(id: int, user_service: UserService = Depends(UserService), actor: TokenData = Depends(get_current_user)):
    _can_view(user_service, actor)
    try:
        return user_service.get_user_by_id(id)
    except NoUserException as error:
        raise HTTPException(404, "User with that id does not exist") from error


# Old direct-password and relinking endpoints are retired to keep one controlled invite flow.
@router.post("/users", include_in_schema=False)
@router.put("/users/", include_in_schema=False)
@router.put("/users/{id}/person", include_in_schema=False)
def legacy_user_write(actor: TokenData = Depends(get_current_user)):
    raise HTTPException(410, "Manage accounts from Users & Access.")
