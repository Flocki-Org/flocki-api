"""Person custom field permissions. Schema management never implies read access.

Legacy fields without a classified tab are restricted to superadministrators.
Roles are authorization only; they never change a person's profile identity.
"""
from fastapi import HTTPException
from src.app.access.service import load_roles, load_grants, is_superadmin
from src.app.customfields.models.database.models import CustomFieldDefinition


class FieldAccess:
    def __init__(self, db, actor):
        self.actor = actor
        self.admin = is_superadmin(db, actor.person_id)
        self.roles = {r.id for r in load_roles(db, actor.person_id, user_id=actor.user_id)} if not self.admin else set()
        self.grants = {g.permission for g in load_grants(db, actor.person_id, user_id=actor.user_id)
                       if g.scope == "global"} if not self.admin else set()

    def allows(self, field, *, edit=False, own=False):
        if field.entity_type != "person" or not field.active or (field.tab and not field.tab.active):
            return False
        tab = field.tab
        if own:
            return bool(tab and not tab.sensitive and field.self_service in
                        ({"editable", "fill_once"} if edit else {"editable", "fill_once", "read_only"}))
        if self.admin:
            return True
        if not tab or "people.view" not in self.grants or "custom_fields.view" not in self.grants:
            return False
        if tab.sensitive and "people.sensitive_view" not in self.grants:
            return False
        if not self.roles.intersection(set(tab.reader_role_ids or []) | set(tab.editor_role_ids or [])):
            return False
        if edit:
            return ("people.edit" in self.grants and "custom_fields.edit" in self.grants
                    and (not tab.sensitive or "people.sensitive_edit" in self.grants)
                    and bool(self.roles.intersection(tab.editor_role_ids or [])))
        return True


def require_field_filter(db, actor, field_id):
    field = db.get(CustomFieldDefinition, field_id)
    if field is None or not FieldAccess(db, actor).allows(field):
        raise HTTPException(403, "This custom field cannot be used as a filter")
