"""Trello management API and OAuth callback."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from src.app.database import get_db, running_on_render
from src.app.people_flows.service import has
from src.app.sermons.access import get_sermon_actor
from src.app.tenancy.gateway import TENANT_HEADER
from src.app.trello import audit, health, initial, mapping, oauth, people, registrations, service, sync, webhooks, worker

log = logging.getLogger(__name__)
router = APIRouter(tags=["Trello"])
callback_router = APIRouter(tags=["Trello"])
webhook_router = APIRouter(tags=["Trello"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)


def _manage(db, actor):
    if not has(db, actor, "integrations.manage"):
        raise HTTPException(403, "Integration permission required")


@router.get("/integrations/trello")
def status(db=DB, actor=Actor):
    manage = has(db, actor, "integrations.manage")
    return service.list_status(db, manage=manage)


@router.post("/integrations/trello/authorize")
def authorize(db=DB, actor=Actor):
    _manage(db, actor)
    return service.start_authorisation(db, actor)


@callback_router.get("/integrations/trello/callback")
def callback(
    request: Request,
    db=DB,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
):
    if oauth.browser_oauth_return(request.headers.get("accept"), request.headers.get("sec-fetch-dest")):
        # Atlassian lands the browser here. The web app finishes sign-in from code and state.
        target = oauth.settings_return_url(code=code, state=state, error=error)
        if "token" in target.lower():
            raise HTTPException(500, "Trello authorisation could not be completed")
        return RedirectResponse(target, status_code=302)
    try:
        return service.complete_callback(db, code=code, state=state, error=error)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Trello callback failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Trello authorisation unavailable") from None


@router.post("/integrations/trello/connections/{connection_id}/reauthorise")
def reauthorise(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.reauthorise(db, actor, connection_id)


@router.post("/integrations/trello/connections/{connection_id}/refresh")
def refresh(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.refresh_connection(db, connection_id, force=True)


@router.post("/integrations/trello/connections/{connection_id}/revoke")
def revoke(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.revoke_connection(db, actor, connection_id)


@router.post("/integrations/trello/connections/{connection_id}/pause")
def pause(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.pause_connection(db, actor, connection_id)


@router.post("/integrations/trello/connections/{connection_id}/resume")
def resume(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.resume_connection(db, actor, connection_id)


@router.delete("/integrations/trello/connections/{connection_id}")
def disconnect(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return service.disconnect_connection(db, actor, connection_id)


class BoardMappingInput(BaseModel):
    connection_id: str
    ministry_id: int
    trello_board_id: str = Field(min_length=1, max_length=64)
    direction: str = "bidirectional"


class BoardMappingUpdate(BaseModel):
    direction: str | None = None
    conflict_policy: str | None = None


class ConflictResolveInput(BaseModel):
    choice: str = Field(min_length=1, max_length=16)


class ColumnMappingItem(BaseModel):
    local_column_id: int
    trello_list_id: str = Field(min_length=1, max_length=64)
    inbound_enabled: bool = True
    outbound_enabled: bool = False
    default_outbound: bool = False


class ColumnMappingsInput(BaseModel):
    mapping_revision: int | None = None
    mappings: list[ColumnMappingItem] = Field(default_factory=list, max_length=200)


class MemberMappingItem(BaseModel):
    person_id: int
    trello_member_id: str = Field(min_length=1, max_length=64)


class MemberMappingsInput(BaseModel):
    mappings: list[MemberMappingItem] = Field(default_factory=list, max_length=200)


class PreviewDecision(BaseModel):
    trello_card_id: str | None = None
    local_task_id: int | None = None
    action: str
    baseline: str | None = None


class PreviewInput(BaseModel):
    mode: str = "map"
    baseline: str | None = None
    decisions: list[PreviewDecision] = Field(default_factory=list, max_length=500)


class ActivateInput(BaseModel):
    preview_id: str
    mapping_revision: int | None = None


class ReconcileInput(BaseModel):
    full: bool = False


@router.get("/integrations/trello/connections/{connection_id}/boards")
def connection_boards(connection_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.list_connection_boards(db, connection_id)


@router.get("/integrations/trello/connections/{connection_id}/boards/{board_id}/lists")
def connection_board_lists(connection_id: str, board_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.list_connection_board_lists(db, connection_id, board_id)


@router.get("/integrations/task-sync/boards")
def list_board_mappings(db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.list_mappings(db)


@router.post("/integrations/task-sync/boards")
def create_board_mapping(data: BoardMappingInput, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.create_mapping(db, actor, data.model_dump())


@router.get("/integrations/task-sync/boards/{mapping_id}")
def get_board_mapping(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.mapping_workspace(db, mapping_id)


@router.put("/integrations/task-sync/boards/{mapping_id}")
def update_board_mapping(mapping_id: str, data: BoardMappingUpdate, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.update_mapping(db, mapping_id, data.model_dump())


@router.delete("/integrations/task-sync/boards/{mapping_id}")
def delete_board_mapping(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.delete_mapping(db, mapping_id)


@router.put("/integrations/task-sync/boards/{mapping_id}/columns")
def save_board_columns(mapping_id: str, data: ColumnMappingsInput, db=DB, actor=Actor):
    _manage(db, actor)
    return mapping.save_column_mappings(db, mapping_id, data.model_dump())


@router.get("/integrations/task-sync/boards/{mapping_id}/members")
def list_board_members(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return people.member_workspace(db, mapping_id)


@router.put("/integrations/task-sync/boards/{mapping_id}/members")
def save_board_members(mapping_id: str, data: MemberMappingsInput, db=DB, actor=Actor):
    _manage(db, actor)
    return people.save_member_mappings(db, actor, mapping_id, data.model_dump())


@router.post("/integrations/task-sync/boards/{mapping_id}/webhook")
def register_board_webhook(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return registrations.register_webhook(db, mapping_id)


@router.delete("/integrations/task-sync/boards/{mapping_id}/webhook")
def unregister_board_webhook(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return registrations.unregister_webhook(db, mapping_id)


@router.get("/integrations/task-sync/status")
def task_sync_status(db=DB, actor=Actor):
    _manage(db, actor)
    return worker.queue_snapshot(db)


@router.get("/integrations/task-sync/health")
def task_sync_health(db=DB, actor=Actor):
    _manage(db, actor)
    return health.health_snapshot(db)


@router.get("/integrations/task-sync/boards/{mapping_id}/conflicts")
def list_board_conflicts(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return sync.list_conflicts(db, mapping_id)


@router.post("/integrations/task-sync/conflicts/{conflict_id}/resolve")
def resolve_board_conflict(conflict_id: str, data: ConflictResolveInput, db=DB, actor=Actor):
    _manage(db, actor)
    return sync.resolve_conflict(db, actor, conflict_id, data.choice)


@router.post("/integrations/task-sync/boards/{mapping_id}/preview")
def preview_board_mapping(mapping_id: str, data: PreviewInput, db=DB, actor=Actor):
    _manage(db, actor)
    return initial.preview_mapping(db, actor, mapping_id, data.model_dump())


@router.post("/integrations/task-sync/boards/{mapping_id}/activate", status_code=202)
def activate_board_mapping(mapping_id: str, data: ActivateInput, db=DB, actor=Actor):
    _manage(db, actor)
    return initial.activate_mapping(db, actor, mapping_id, data.model_dump())


@router.post("/integrations/task-sync/boards/{mapping_id}/reconcile", status_code=202)
def reconcile_board_mapping(mapping_id: str, data: ReconcileInput | None = None, db=DB, actor=Actor):
    _manage(db, actor)
    return initial.request_reconcile(db, actor, mapping_id, (data.model_dump() if data is not None else {}))


@router.post("/integrations/task-sync/boards/{mapping_id}/pause")
def pause_board_mapping(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return initial.pause_mapping(db, mapping_id)


@router.post("/integrations/task-sync/boards/{mapping_id}/resume")
def resume_board_mapping(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return initial.resume_mapping(db, mapping_id)


@router.get("/integrations/task-sync/jobs/{job_id}")
def read_sync_job(job_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return initial.get_job(db, job_id)


@router.post("/integrations/task-sync/jobs/{job_id}/retry")
def retry_sync_job(job_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return health.retry_job(db, actor, job_id)


@router.get("/integrations/task-sync/boards/{mapping_id}/history")
def board_sync_history(mapping_id: str, db=DB, actor=Actor):
    _manage(db, actor)
    return audit.list_history(db, mapping_id)


def _webhook_registration(registration_id: str, request: Request) -> dict:
    registration = webhooks.lookup_registration(registration_id)
    if registration is None or registration["tenant"].is_demo:
        raise HTTPException(404, "Not found")
    tenant_header = request.headers.get(TENANT_HEADER)
    if (running_on_render() or tenant_header is not None) and tenant_header != registration["tenant"].slug:
        raise HTTPException(404, "Not found")
    return registration


@webhook_router.head("/webhooks/trello/{registration_id}")
def webhook_head(registration_id: str, request: Request):
    registration = _webhook_registration(registration_id, request)
    if registration["status"] == "disconnected":
        raise HTTPException(410, "Webhook registration is disconnected")
    if registration["status"] not in webhooks.LIVE_REGISTRATION:
        raise HTTPException(404, "Not found")
    return Response(status_code=200)


@webhook_router.post("/webhooks/trello/{registration_id}")
async def webhook_post(registration_id: str, request: Request):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > webhooks.MAX_WEBHOOK_BYTES:
        raise HTTPException(413, "Payload too large")
    body = await request.body()
    if len(body) > webhooks.MAX_WEBHOOK_BYTES:
        raise HTTPException(413, "Payload too large")
    registration = await run_in_threadpool(_webhook_registration, registration_id, request)
    signature = request.headers.get("X-Trello-Webhook", "")
    try:
        return await run_in_threadpool(webhooks.accept_webhook, registration, signature, body)
    except HTTPException:
        raise
    except Exception as exc:
        log.warning("Trello webhook failed (%s)", type(exc).__name__)
        raise HTTPException(503, "Webhook unavailable") from None
