from typing import Optional

from fastapi import APIRouter, Depends, Request, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from src.app.access.people_privacy import SENSITIVE_FIELDS
from src.app.imports.models.bundle import ImportBundle
from src.app.imports.services.importService import ImportService
from src.app.users.models.user import User
from src.app.users.routers.login import get_current_user

class ImportRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await handle(request)
            except RequestValidationError as exc:
                # FastAPI's default details include the original input, which
                # can be an entire person record when a required field is missing.
                return JSONResponse(
                    {"detail": [
                        {"loc": error["loc"], "type": error["type"], "msg": "Check this import field."}
                        for error in exc.errors()
                    ]},
                    status_code=422,
                    headers={"Cache-Control": "private, no-store"},
                )

        return handler


router = APIRouter(tags=["Imports"], route_class=ImportRoute)


@router.post("/imports/elvanto")
def import_elvanto(bundle: ImportBundle, service: ImportService = Depends(ImportService),
                   current_user: User = Depends(get_current_user)):
    """Import people, households, groups, categories and custom fields.

    The same external ids can be submitted again. Existing rows are updated and
    unknown source fields are stored with the external reference.
    """
    from src.app.access.service import require_global, is_superadmin
    if (bundle.custom_fields or bundle.custom_field_values) and not is_superadmin(service.db, current_user.person_id):
        raise HTTPException(403, "Custom field imports require a superadmin")
    if any(row.address for row in bundle.households) or any(
        row.address_parts("home") or row.address_parts("mailing") for row in bundle.people
    ):
        require_global(service.db, current_user.person_id, "addresses.edit", user_id=current_user.user_id)
    if any(SENSITIVE_FIELDS.intersection(row.model_fields_set) for row in bundle.people):
        require_global(service.db, current_user.person_id, "people.sensitive_edit", user_id=current_user.user_id)
    if bundle.memberships:
        require_global(service.db, current_user.person_id, "groups.assign_leaders", user_id=current_user.user_id)
    return service.import_bundle(bundle, actor_user_id=current_user.user_id)


@router.get("/imports/errors")
def import_errors(source: Optional[str] = None, service: ImportService = Depends(ImportService),
                  current_user: User = Depends(get_current_user)):
    from src.app.access.service import is_superadmin
    if not is_superadmin(service.db, current_user.person_id):
        raise HTTPException(403, "Import error details require a superadmin")
    return service.errors(source)
