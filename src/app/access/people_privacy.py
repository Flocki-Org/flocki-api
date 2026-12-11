"""Separate directory permissions from pastoral and health-related fields."""
import json

from fastapi.routing import APIRoute
from starlette.responses import JSONResponse

from src.app.access.service import require_global

SENSITIVE_FIELDS = {
    "pastoral_notes", "allergies", "emergency_notes", "emergency_contacts",
    "special_requirements", "membership_transfer_notes", "reason_for_leaving",
}


def check_private_write(db, actor, profile):
    if SENSITIVE_FIELDS.intersection(profile.model_fields_set):
        require_global(db, actor.person_id, "people.sensitive_edit", user_id=actor.user_id)


def _redact(value):
    if isinstance(value, dict):
        return {key: _redact(item) for key, item in value.items() if key not in SENSITIVE_FIELDS}
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


class DirectoryRoute(APIRoute):
    def get_route_handler(self):
        handle = super().get_route_handler()

        async def handler(request):
            response = await handle(request)
            actor = getattr(request.state, "access_actor", None)
            if actor is None or not isinstance(response, JSONResponse) or response.status_code >= 400 or not response.body:
                return response
            # Authorization result was computed in the sync request dependency.
            if not getattr(request.state, "directory_private_view", False):
                response.body = response.render(_redact(json.loads(response.body)))
                response.headers["Content-Length"] = str(len(response.body))
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return handler
