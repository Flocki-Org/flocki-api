from hashlib import sha256
import json

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from sqlalchemy import select

from src.app.access.models import Role
from src.app.access.service import is_superadmin, lock_access_changes
from src.app.audit.daos.auditDAO import AuditDAO
from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldTab
from src.app.customfields.models.fields import (
    AnswerPatch, CreateCustomField, CustomFieldDefinitionView, CustomFieldValueInput,
    CustomFieldValueView, TabInput, TabView, UpdateCustomField,
)
from src.app.customfields.policy import FieldAccess
from src.app.customfields.services.customFieldService import CustomFieldService, NoCustomFieldException
from src.app.customfields.validation import CustomFieldValidationError
from src.app.people.models.database.models import Person
from src.app.users.routers.login import get_current_user


class PrivateFieldsRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()
        async def private(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "Check the custom field inputs"}, status_code=422)
            response.headers["Cache-Control"] = "private, no-store"
            return response
        return private


router = APIRouter(tags=["Custom fields"], route_class=PrivateFieldsRoute)


def admin(service, actor):
    if not is_superadmin(service.dao.db, actor.person_id):
        raise HTTPException(403, "Custom field settings require a superadmin")


def fail_on_invalid(operation):
    try:
        return operation()
    except NoCustomFieldException as exc:
        raise HTTPException(404, str(exc)) from exc
    except CustomFieldValidationError as exc:
        raise HTTPException(400, str(exc)) from exc


def record(service, actor, kind, entity_id, action, summary=None):
    AuditDAO(service.dao.db).record(kind, entity_id, action, summary, actor.user_id)
    service.dao.db.commit()


@router.get("/custom-fields/tabs", response_model=list[TabView])
def list_tabs(service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    admin(service, actor)
    return service.dao.db.scalars(select(CustomFieldTab).order_by(CustomFieldTab.display_order, CustomFieldTab.id)).all()


def save_tab(service, actor, payload, tab_id=None):
    db = service.dao.db
    lock_access_changes(db)
    admin(service, actor)
    data = payload.model_dump(exclude={"expected_revision"})
    data["name"] = data["name"].strip()
    if not data["name"]:
        raise HTTPException(400, "Enter a tab name")
    roles = set(data["reader_role_ids"]) | set(data["editor_role_ids"])
    if roles and set(db.scalars(select(Role.id).where(Role.id.in_(roles))).all()) != roles:
        raise HTTPException(400, "Choose roles from this church")
    for key in ("reader_role_ids", "editor_role_ids"):
        data[key] = sorted(set(data[key]))
    existing = db.scalar(select(CustomFieldTab).where(CustomFieldTab.name == data["name"]))
    if existing and existing.id != tab_id:
        raise HTTPException(409, "A tab with that name already exists")
    if tab_id is None:
        if len(db.scalars(select(CustomFieldTab.id)).all()) >= 30:
            raise HTTPException(409, "A church can define up to 30 tabs")
        tab = CustomFieldTab(**data)
        db.add(tab)
    else:
        tab = db.scalar(select(CustomFieldTab).where(CustomFieldTab.id == tab_id).with_for_update())
        if tab is None:
            raise HTTPException(404, "Tab not found")
        if tab.revision != payload.expected_revision:
            raise HTTPException(409, "This tab changed. Reload and try again.")
        for key, value in data.items():
            setattr(tab, key, value)
        tab.revision += 1
        if tab.sensitive:
            for field in db.scalars(select(CustomFieldDefinition).where(CustomFieldDefinition.tab_id == tab.id)):
                if field.self_service != "hidden":
                    field.self_service = "hidden"
                    field.revision += 1
    db.flush()
    AuditDAO(db).record("custom_field_tab", tab.id, "create" if tab_id is None else "update",
                        {"role_ids": sorted(roles), "sensitive": tab.sensitive, "active": tab.active}, actor.user_id)
    db.commit()
    return tab


@router.post("/custom-fields/tabs", response_model=TabView, status_code=201)
def create_tab(payload: TabInput, service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    return save_tab(service, actor, payload)


@router.put("/custom-fields/tabs/{tab_id}", response_model=TabView)
def update_tab(tab_id: int, payload: TabInput, service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    return save_tab(service, actor, payload, tab_id)


@router.get("/custom-fields", response_model=list[CustomFieldDefinitionView])
def list_custom_fields(entity_type: str | None = "person", include_inactive: bool = False,
                       service: CustomFieldService = Depends(CustomFieldService), current_user=Depends(get_current_user)):
    access = FieldAccess(service.dao.db, current_user)
    return [service._definition(row) for row in service.dao.list_definitions(entity_type, include_inactive)
            if (access.admin and include_inactive) or access.allows(row)]


@router.post("/custom-fields", status_code=201, response_model=CustomFieldDefinitionView)
def create_custom_field(payload: CreateCustomField, service: CustomFieldService = Depends(CustomFieldService),
                        current_user=Depends(get_current_user)):
    lock_access_changes(service.dao.db)
    admin(service, current_user)
    field = fail_on_invalid(lambda: service.create(payload))
    record(service, current_user, "custom_field", field.id, "create")
    return field


@router.put("/custom-fields/{field_id}", response_model=CustomFieldDefinitionView)
def update_custom_field(field_id: int, payload: UpdateCustomField, service: CustomFieldService = Depends(CustomFieldService),
                        current_user=Depends(get_current_user)):
    lock_access_changes(service.dao.db)
    admin(service, current_user)
    field = fail_on_invalid(lambda: service.update(field_id, payload))
    record(service, current_user, "custom_field", field.id, "update")
    return field


@router.delete("/custom-fields/{field_id}")
def delete_custom_field(field_id: int, service: CustomFieldService = Depends(CustomFieldService), current_user=Depends(get_current_user)):
    lock_access_changes(service.dao.db)
    admin(service, current_user)
    field = fail_on_invalid(lambda: service.delete(field_id))
    record(service, current_user, "custom_field", field_id, "archive")
    return field


def person_row(service, person_id, lock=False):
    query = select(Person).where(Person.id == person_id)
    if lock:
        query = query.with_for_update()
    person = service.dao.db.scalar(query)
    if person is None:
        raise HTTPException(404, "Person not found")
    return person


def profile(service, actor, person_id, own=False):
    person_row(service, person_id)
    access = FieldAccess(service.dao.db, actor)
    if not own and not (access.admin or "people.view" in access.grants):
        raise HTTPException(403, "People access required")
    values = {v.field_id: v.value for v in service.values_for("person", person_id)}
    sections = {}
    for field in service.dao.list_definitions("person"):
        if not access.allows(field, own=own):
            continue
        tab = field.tab
        can_edit = access.allows(field, edit=True, own=own)
        value = values.get(field.id)
        if own and field.self_service == "fill_once" and value is not None:
            can_edit = False
        section = sections.setdefault(field.tab_id, {
            "id": field.tab_id, "name": tab.name if tab else "Additional details",
            "display_order": tab.display_order if tab else 0, "fields": [],
        })
        definition = service._definition(field).model_dump(mode="json")
        section["fields"].append({**definition, "value": value, "can_edit": can_edit})
    result = sorted(sections.values(), key=lambda s: (s["display_order"], s["id"] or 0))
    # The revision is tied to visible field metadata, permission flags and answers.
    revision = sha256(json.dumps(result, sort_keys=True, default=str).encode()).hexdigest()
    return {"sections": result, "revision": revision}


def update_answers(service, actor, person_id, changes, own=False, revision=None):
    db = service.dao.db
    lock_access_changes(db)
    person_row(service, person_id, lock=True)
    current = profile(service, actor, person_id, own)
    if revision is not None and revision != current["revision"]:
        raise HTTPException(409, "The profile changed. Reload and try again.")
    allowed = {field["id"] for section in current["sections"] for field in section["fields"] if field["can_edit"]}
    if any(item.field_id not in allowed for item in changes):
        raise HTTPException(403, "You cannot edit one or more of these fields")
    fail_on_invalid(lambda: service.set_values("person", person_id, changes, commit=False))
    AuditDAO(db).record("person_custom_fields", person_id, "update",
                        {"field_ids": [item.field_id for item in changes]}, actor.user_id)
    db.commit()
    return profile(service, actor, person_id, own)


@router.get("/people/{person_id}/custom-fields/profile")
def read_profile(person_id: int, service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    return profile(service, actor, person_id)


@router.patch("/people/{person_id}/custom-fields/profile")
def update_profile(person_id: int, payload: AnswerPatch, service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    return update_answers(service, actor, person_id, payload.changes, revision=payload.revision)


@router.get("/auth/me/custom-fields")
def self_profile(service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    if actor.person_id is None:
        return {"sections": [], "revision": sha256(b"[]").hexdigest()}
    return profile(service, actor, actor.person_id, own=True)


@router.patch("/auth/me/custom-fields")
def self_update(payload: AnswerPatch, service: CustomFieldService = Depends(CustomFieldService), actor=Depends(get_current_user)):
    if actor.person_id is None:
        raise HTTPException(403, "No linked person profile")
    return update_answers(service, actor, actor.person_id, payload.changes, True, payload.revision)


@router.get("/people/{person_id}/custom-fields", response_model=list[CustomFieldValueView])
def get_person_custom_fields(person_id: int, service: CustomFieldService = Depends(CustomFieldService), current_user=Depends(get_current_user)):
    visible = {f["id"] for section in profile(service, current_user, person_id)["sections"] for f in section["fields"]}
    return [answer for answer in service.values_for("person", person_id) if answer.field_id in visible]


@router.put("/people/{person_id}/custom-fields", response_model=list[CustomFieldValueView])
def set_person_custom_fields(person_id: int, values: list[CustomFieldValueInput], service: CustomFieldService = Depends(CustomFieldService), current_user=Depends(get_current_user)):
    update_answers(service, current_user, person_id, values)
    return get_person_custom_fields(person_id, service, current_user)
