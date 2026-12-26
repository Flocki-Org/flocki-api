"""Separate directory permissions from pastoral and health-related fields."""
import json

from fastapi.routing import APIRoute

from src.app.people.models.people import UpdatePerson
from src.app.access.service import require_global, is_superadmin
from fastapi import HTTPException

SENSITIVE_FIELDS = {
    "pastoral_notes", "allergies", "emergency_notes", "emergency_contacts",
    "special_requirements", "membership_transfer_notes", "reason_for_leaving",
}


def check_private_write(db, actor, profile):
    if getattr(profile, "custom_fields", None):
        if not is_superadmin(db, actor.person_id):
            raise HTTPException(403, "Edit custom fields through their dedicated profile section")
        from src.app.customfields.services.customFieldService import CustomFieldService, NoCustomFieldException
        from src.app.customfields.daos.customFieldDAO import CustomFieldDAO
        from src.app.customfields.validation import CustomFieldValidationError
        try:
            CustomFieldService(CustomFieldDAO(db)).prepare_values("person", profile.custom_fields)
        except (NoCustomFieldException, CustomFieldValidationError) as exc:
            raise HTTPException(400, str(exc)) from exc
    if "addresses" in profile.model_fields_set and (profile.addresses or isinstance(profile, UpdatePerson)):
        require_global(db, actor.person_id, "addresses.edit", user_id=actor.user_id)
    if SENSITIVE_FIELDS.intersection(profile.model_fields_set):
        require_global(db, actor.person_id, "people.sensitive_edit", user_id=actor.user_id)


def redact_custom_fields(value):
    if isinstance(value, dict):
        return {key: ([] if key == "custom_fields" else redact_custom_fields(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact_custom_fields(item) for item in value]
    return value


def _redact(value):
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items() if key not in SENSITIVE_FIELDS}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def redact_addresses(value, allowed_people):
    if isinstance(value, list):
        return [redact_addresses(item, allowed_people) for item in value]
    if not isinstance(value, dict):
        return value
    result = dict(value)
    if "addresses" in result:
        if result.get("id") in allowed_people:
            result["addresses"] = [address for address in result["addresses"] if address.get("type") == "home"]
            result["can_edit_home_address"] = True
        else:
            result["addresses"] = []
            result["can_edit_home_address"] = False
    if "leader" in result and "people" in result:
        # A household has its own access boundary. Scoped leaders use the member endpoint.
        result["address"] = None
    return {key: redact_addresses(item, allowed_people) for key, item in result.items()}


class DirectoryRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request):
            response = await handle(request)
            actor = getattr(request.state, "access_actor", None)
            if actor is None or response.headers.get("content-type", "").split(";")[0] != "application/json" or response.status_code >= 400 or not response.body:
                return response
            # Authorization result was computed in the sync request dependency.
            data = json.loads(response.body)
            if not getattr(request.state, "custom_field_admin", False):
                data = redact_custom_fields(data)
            if not getattr(request.state, "directory_private_view", False):
                data = _redact(data)
            if not getattr(request.state, "address_view", False):
                data = redact_addresses(data, getattr(request.state, "study_people", set()))
            response.body = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            response.headers["Content-Length"] = str(len(response.body))
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return handler
