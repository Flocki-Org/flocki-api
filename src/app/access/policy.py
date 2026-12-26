"""App-wide authorization: use registered routes, never client-supplied route names."""
from fastapi import Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.access.ministry import coordinator_groups
from src.app.access.leadership import managed_groups
from src.app.access.group_scope import administered_groups, study_groups, study_people
from src.app.access.service import is_superadmin, require_global, scopes_for
from src.app.database import get_db
from src.app.events.models.database.models import EventOccurrence, EventSeries
from src.app.groups.models.database.models import GroupImage
from src.app.people.models.database.models import HouseholdImage, PersonImage
from src.app.users.routers.login import get_current_user
from src.app.users.services.authService import AuthService

PUBLIC = {
    ("POST", "/ministry-rosters/invitation/preview"),
    ("POST", "/ministry-rosters/invitation/reply"),
    ("POST", "/notification-rules/email-options"),
    ("POST", "/notification-rules/email-unsubscribe"),
    ("POST", "/notification-rules/email-feedback"),
    ("POST", "/integrations/slack/deliver"),
    ("POST", "/webhooks/telegram/{integration_id}"),
    ("HEAD", "/webhooks/trello/{registration_id}"),
    ("POST", "/webhooks/trello/{registration_id}"),
    ("GET", "/integrations/trello/callback"),
    ("GET", "/website-api/website"), ("GET", "/website-api/website/images/{image_id}"),
    ("GET", "/website-api/events"), ("GET", "/website-api/services"), ("GET", "/website-api/sermons"),
    ("GET", "/"), ("GET", "/healthz"), ("GET", "/church/logo"),
    ("GET", "/tenant/bootstrap"),
    ("POST", "/tenant/setup/exchange"),
    ("POST", "/tenant/setup/logo"),
    ("POST", "/tenant/setup/complete"),
    ("POST", "/internal/provisioning/tokens"),
    ("POST", "/login"), ("POST", "/login_with_google_token"),
    ("POST", "/auth/web-login"), ("POST", "/auth/refresh"),
    ("POST", "/auth/logout"), ("POST", "/auth/accept-invite"),
    ("GET", "/browser-auth/status"), ("POST", "/browser-auth/login"), ("POST", "/browser-auth/refresh"), ("POST", "/browser-auth/logout"),
}
INDEPENDENT = {
    "src.app.slack",
    "src.app.telegram.router",
    "src.app.trello.router",
    "src.app.venues.router",
    "src.app.rosters.router",
    "src.app.events.routers.event",
    "src.app.events.attendance",
    "src.app.events.routers.handover",
    "src.app.events.routers.named_template",
    "src.app.events.routers.planning_reference",
    "src.app.events.routers.planning_songs",
    "src.app.sermons.router",
    "src.app.notifications.router",
    "src.app.domain_events.router",
    "src.app.domain_events.access_requests",
    "src.app.people_flows.router",
    "src.app.ministry_tasks.router",
    "src.app.reporting.router",
    "src.app.access.router",
    "src.app.groups.member_maps",
    "src.app.users.routers.account",
    "src.app.users.routers.profile",
    "src.app.users.routers.user",
}
ROUTE_OVERRIDES = {
    ("GET", "/website"): "website.edit",
    ("PUT", "/website"): "website.edit",
    ("GET", "/website/history/{version}"): "website.edit",
    ("POST", "/website/images"): "website.edit",
    ("GET", "/website/images/{image_id}"): "website.edit",
    ("POST", "/website/publish"): "website.publish",
    ("POST", "/website/unpublish"): "website.publish",
    ("POST", "/departments/{department_id}/leaders"): "departments.assign_leaders",
    ("DELETE", "/departments/{department_id}/leaders/{person_id}"): "departments.assign_leaders",
    ("PUT", "/people/{person_id}/home-address"): "authenticated",
    ("GET", "/people/{person_id}/home-address"): "authenticated",
    ("POST", "/groups/{group_id}/administrators"): "roles.assign",
    ("DELETE", "/groups/{group_id}/administrators/{person_id}"): "roles.assign",
    ("POST", "/groups/roles"): "roles.assign",
    ("PUT", "/groups/roles/{role_id}"): "roles.assign",
    ("DELETE", "/groups/roles/{role_id}"): "roles.assign",
    ("POST", "/groups/{group_id}/members"): "member_change",
    ("PUT", "/groups/{group_id}/members/{person_id}"): "member_change",
    ("DELETE", "/groups/{group_id}/members/{person_id}"): "member_change",
    ("POST", "/songs/service-suggestions"): "songs.view",
    ("POST", "/song-booklets"): "song_sheets.view",
    ("GET", "/export_songs"): "song_usage.export",
    ("POST", "/upload_songs"): "imports.create",
    ("POST", "/people/add_people_from_spreadsheet"): "imports.create",
    ("POST", "/imports/elvanto"): "imports.create",
    ("POST", "/people/{person_id}/archive"): "people.delete",
    ("POST", "/people/{person_id}/restore"): "people.edit",
    ("PUT", "/people/profile_image"): "people.edit",
    ("PUT", "/households/household_image"): "households.edit",
    ("GET", "/dashboard/summary"): "dashboard.view",
    ("POST", "/church"): "church.edit",
    ("POST", "/people/merge/preview"): "superadmin",
    ("POST", "/people/merge"): "superadmin",
    ("DELETE", "/church"): "superadmin",
}
ACTIONS = {"GET": "view", "HEAD": "view", "POST": "create", "PUT": "edit", "PATCH": "edit", "DELETE": "delete"}
ROOT_ENTITIES = {
    "people": "people", "peope": "people", "reference-data": "people",
    "service-types": "people", "households": "households", "addresses": "addresses",
    "groups": "groups", "departments": "departments", "custom-fields": "custom_fields",
    "church": "church", "songs": "songs", "song": "songs", "authors": "songs", "author": "songs",
    "song_sheet": "song_sheets", "sheet_types": "song_sheets", "image": "media",
    "images": "media", "media": "media", "imports": "imports",
}


def rule(method: str, path: str, module: str) -> str | None:
    if (method, path) in PUBLIC:
        return "public"
    if module in INDEPENDENT or path == "/events/occurrences/{series_id}/{original_date}/booklets/{kind}":
        return "independent"
    if (method, path) in ROUTE_OVERRIDES:
        return ROUTE_OVERRIDES[method, path]
    if path == "/auth/me/custom-fields":
        return "authenticated"
    if path in {"/auth/me", "/dashboard/layout", "/navigation/menu-order", "/search"} or (path == "/church/identity" and method == "GET"):
        return "authenticated"
    if path in {"/images/{id}", "/media/item/{id}"} and method in {"GET", "HEAD"}:
        return "media_parent"
    if path in {"/access/assignment-people", "/access/assignment-groups"} and method == "GET":
        return "people.lookup" if path.endswith("people") else "groups.lookup"
    if path == "/access/audit" and method == "GET":
        return "audit.view"
    if path in {"/people/directory/views", "/people/directory/views/{view_id}", "/people/directory/export"}:
        return "people.view"
    root = path.strip("/").split("/")[0]
    entity = ROOT_ENTITIES.get(root)
    action = ACTIONS.get(method)
    if entity and action:
        if entity in {"households", "groups", "departments", "people"} and (
            path.endswith(("/members", "/leaders", "/administrators", "/relationships", "/groups", "/people"))
            and path != "/" + root and method == "POST"
            or method == "DELETE" and path.count("/") >= 4
            or path.endswith(("/archive", "/restore")) and entity == "groups" and method == "POST"
        ):
            action = "delete" if path.endswith("/archive") else "edit"
        return f"{entity}.{action}"
    return None


def media_parent_permissions(db, media_id):
    restrictions = set()
    if db.scalar(select(PersonImage.id).where(PersonImage.image_id == media_id).limit(1)):
        restrictions.add("people.view")
    if db.scalar(select(HouseholdImage.id).where(HouseholdImage.image_id == media_id).limit(1)):
        restrictions.add("households.view")
    if db.scalar(select(GroupImage.id).where(GroupImage.image_id == media_id).limit(1)):
        restrictions.add("groups.view")
    if db.scalar(select(EventOccurrence.id).where(EventOccurrence.image_id == media_id).limit(1)) or db.scalar(
        select(EventSeries.id).where(EventSeries.image_id == media_id).limit(1)
    ):
        restrictions.add("events.view")
    return restrictions


def enforce_access(request: Request, db: Session = Depends(get_db), auth: AuthService = Depends(AuthService)):
    route = request.scope.get("route")
    path = getattr(route, "path", "")
    module = getattr(getattr(route, "endpoint", None), "__module__", "")
    permission = rule(request.method, path, module)
    if permission == "public":
        return
    header = request.headers.get("Authorization", "")
    scheme, _, token = header.partition(" ")
    if scheme.casefold() != "bearer" or not token:
        raise HTTPException(401, "Sign in required", headers={"WWW-Authenticate": "Bearer"})
    actor = get_current_user(token=token, auth_service=auth)
    request.state.access_actor = actor
    db.info["notification_actor"] = actor.user_id
    if request.method == "POST":
        db.info["notification_endpoint"] = getattr(route.endpoint, "__name__", None)
    if module.startswith("src.app.people.routers."):
        request.state.address_view = "global" in scopes_for(db, actor.person_id, "addresses.view", user_id=actor.user_id)
        request.state.study_people = study_people(db, actor.person_id) if not request.state.address_view else set()

        request.state.custom_field_admin = is_superadmin(db, actor.person_id)
        request.state.directory_private_view = "global" in scopes_for(db, actor.person_id, "people.sensitive_view", user_id=actor.user_id)
    if permission in {"authenticated", "independent"}:
        return
    if permission is None:
        raise HTTPException(403, "Access is not configured for this action")
    if is_superadmin(db, actor.person_id):
        return
    if permission == "groups.view" and request.method == "GET" and "global" not in scopes_for(db, actor.person_id, permission, user_id=actor.user_id):
        visible = study_groups(db, actor.person_id) | administered_groups(db, actor.person_id) | coordinator_groups(db, actor.person_id) | managed_groups(db, actor.person_id)
        group_id = request.path_params.get("group_id")
        if visible and (path in {"/groups", "/groups/roles"} or group_id and str(group_id).isdigit() and int(group_id) in visible):
            return
    if path == "/addresses/suggest" and study_groups(db, actor.person_id):
        return
    if permission == "roles.assign" and path.startswith("/groups/"):
        require_global(db, actor.person_id, "groups.assign_leaders", user_id=actor.user_id)
    if path.startswith("/addresses") and request.method in {"PUT", "POST"}:
        require_global(db, actor.person_id, "addresses.view", user_id=actor.user_id)
    if permission == "member_change":
        # The handler checks the old and requested membership roles.
        return
    if permission == "people.lookup" and (administered_groups(db, actor.person_id) or coordinator_groups(db, actor.person_id) or managed_groups(db, actor.person_id)):
        return
    if permission == "people.lookup" and any("global" in scopes_for(db, actor.person_id, grant, user_id=actor.user_id) for grant in
        ("people.lookup", "people.view", "users.invite", "roles.view", "roles.assign")):
        return
    if permission == "groups.lookup" and "global" in scopes_for(db, actor.person_id, "groups.view", user_id=actor.user_id):
        return
    if permission == "media_parent":
        try:
            permissions = media_parent_permissions(db, int(request.path_params["id"])) or {"media.view"}
            authorised = all("global" in scopes_for(db, actor.person_id, key, user_id=actor.user_id) for key in permissions)
        except (ValueError, KeyError):
            authorised = False
        if not authorised:
            raise HTTPException(404, "Media not found")
        return
    if permission == "superadmin":
        raise HTTPException(403, "Superadmin access required")
    require_global(db, actor.person_id, permission, user_id=actor.user_id)
    if path == "/songs" and request.query_params.get("sort_by") in {"last_used", "next_scheduled", "services_last_3_months"}:
        require_global(db, actor.person_id, "song_usage.view", user_id=actor.user_id)
