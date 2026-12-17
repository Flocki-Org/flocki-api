from typing import Optional

from fastapi import APIRouter, Depends

from src.app.access.people_privacy import SENSITIVE_FIELDS
from src.app.imports.models.bundle import ImportBundle
from src.app.imports.services.importService import ImportService
from src.app.users.models.user import User
from src.app.users.routers.login import get_current_user

router = APIRouter(tags=["Imports"])


@router.post("/imports/elvanto")
def import_elvanto(bundle: ImportBundle, service: ImportService = Depends(ImportService),
                   current_user: User = Depends(get_current_user)):
    """Import people, households, groups, categories and custom fields.

    The same external ids can be submitted again. Existing rows are updated and
    unknown source fields are stored with the external reference.
    """
    from src.app.access.service import require_global
    if any(row.address for row in bundle.households) or any(
        row.address_parts("home") or row.address_parts("mailing") for row in bundle.people
    ):
        require_global(service.db, current_user.person_id, "addresses.edit", user_id=current_user.user_id)
    if any(SENSITIVE_FIELDS.intersection(row.model_fields_set) for row in bundle.people):
        require_global(service.db, current_user.person_id, "people.sensitive_edit", user_id=current_user.user_id)
    if bundle.memberships:
        require_global(service.db, current_user.person_id, "groups.assign_leaders", user_id=current_user.user_id)
    return service.import_bundle(bundle)


@router.get("/imports/errors")
def import_errors(source: Optional[str] = None, service: ImportService = Depends(ImportService),
                  current_user: User = Depends(get_current_user)):
    return service.errors(source)
