from fastapi import Depends
from sqlalchemy import select
from src.app.people.models.database.models import Person

from src.app.customfields.daos.customFieldDAO import CustomFieldDAO
from src.app.customfields.models.database import models
from src.app.customfields.models.fields import (
    CreateCustomField,
    CustomFieldDefinitionView,
    CustomFieldOptionView,
    CustomFieldValueView,
    UpdateCustomField,
)
from src.app.customfields.validation import (
    FIELD_TYPES,
    SELECT_TYPES,
    CustomFieldValidationError,
    display_custom_value,
    empty_value_columns,
    normalise_custom_value,
)


class NoCustomFieldException(Exception):
    pass


class CustomFieldInUseException(Exception):
    pass


class CustomFieldService:
    def __init__(self, dao: CustomFieldDAO = Depends(CustomFieldDAO)):
        self.dao = dao

    def list_definitions(self, entity_type=None, include_inactive=False):
        return [self._definition(row) for row in self.dao.list_definitions(entity_type, include_inactive)]

    def get(self, field_id):
        row = self.dao.get(field_id)
        if row is None:
            raise NoCustomFieldException("Custom field does not exist")
        return self._definition(row)

    def create(self, payload: CreateCustomField):
        self._validate_definition(payload.field_type, payload.options, payload.default_value)
        self._validate_tab(payload.tab_id, payload.self_service)
        if not payload.name.strip() or payload.entity_type != "person":
            raise CustomFieldValidationError("Enter a name for a Person field")
        if len(self.dao.list_definitions("person", True)) >= 200:
            raise CustomFieldValidationError("A church can define up to 200 custom fields")
        if self.dao.get_by_name(payload.entity_type, payload.name):
            raise CustomFieldValidationError("A custom field with that name already exists for this entity")
        field = models.CustomFieldDefinition(
            tab_id=payload.tab_id,
            self_service=payload.self_service,
            name=payload.name.strip(),
            description=payload.description,
            field_type=payload.field_type,
            required=payload.required,
            active=payload.active,
            display_order=payload.display_order,
            default_value=payload.default_value,
            entity_type=payload.entity_type,
        )
        for option in payload.options:
            field.options.append(self._option(option))
        return self._definition(self.dao.add(field))

    def update(self, field_id, payload: UpdateCustomField):
        field = self.dao.get(field_id)
        if field is None:
            raise NoCustomFieldException("Custom field does not exist")
        data = payload.model_dump(exclude_unset=True)
        expected = data.pop("expected_revision", None)
        if expected is not None and expected != field.revision:
            raise CustomFieldValidationError("This field changed. Reload and try again.")
        options = data.pop("options", None)
        if data.get("field_type", field.field_type) != field.field_type or data.get("entity_type", field.entity_type) != field.entity_type:
            raise CustomFieldValidationError("Field type cannot be changed. Create a new field instead.")
        if "name" in data:
            data["name"] = (data["name"] or "").strip()
            if not data["name"] or len(data["name"]) > 120:
                raise CustomFieldValidationError("Enter a field name (up to 120 characters)")
            duplicate = self.dao.get_by_name(field.entity_type, data["name"])
            if duplicate and duplicate.id != field.id:
                raise CustomFieldValidationError("A custom field with that name already exists")
        self._validate_tab(data.get("tab_id", field.tab_id), data.get("self_service", field.self_service))
        if any(data.get(key, True) is None for key in ("active", "required", "display_order", "self_service")):
            raise CustomFieldValidationError("Invalid field settings")
        field_type = data.get("field_type", field.field_type)
        if "field_type" in data or options is not None or "default_value" in data:
            option_inputs = payload.options if options is not None else [
                type("Opt", (), {"value": option.value, "label": option.label}) for option in field.options
            ]
            self._validate_definition(field_type, option_inputs, data.get("default_value", field.default_value))
        field.revision += 1
        for key, value in data.items():
            setattr(field, key, value)
        if options is not None:
            requested = {option.value: option for option in map(self._option, payload.options)}
            for existing in list(field.options):
                option = requested.pop(existing.value, None)
                if option is None:
                    existing.active = False
                else:
                    existing.label = option.label
                    existing.display_order = option.display_order
                    existing.active = option.active
            field.options.extend(requested.values())
        return self._definition(self.dao.save(field))

    def delete(self, field_id):
        field = self.dao.get(field_id)
        if field is None:
            raise NoCustomFieldException("Custom field does not exist")
        field.active = False
        field.revision += 1
        return self._definition(self.dao.save(field))

    def values_for(self, entity_type, entity_id):
        views = []
        for row in self.dao.values_for_entity(entity_type, entity_id):
            views.append(CustomFieldValueView(
                field_id=row.field_id,
                name=row.field.name,
                field_type=row.field.field_type,
                value=display_custom_value(row.field.field_type, row),
            ))
        return views

    def prepare_values(self, entity_type, items, entity_id=None):
        prepared = []
        if len(items) > 200 or len({item.field_id for item in items}) != len(items):
            raise CustomFieldValidationError("Supply each custom field at most once")
        for item in items:
            field = self.dao.get(item.field_id)
            if field is None or not field.active or field.entity_type != entity_type or (field.tab and not field.tab.active):
                raise NoCustomFieldException("Custom field is not available")
            option_values = [option.value for option in field.options if option.active]
            # Historical choices can remain on that answer, but cannot be
            # newly selected for a different person.
            if entity_id is not None and field.field_type in SELECT_TYPES:
                existing = self.dao.get_value(field.id, entity_type, entity_id)
                previous = display_custom_value(field.field_type, existing)
                previous = previous if isinstance(previous, list) else [previous]
                option_values += [option.value for option in field.options if not option.active and option.value in previous]
            columns = normalise_custom_value(field.field_type, item.value, option_values, required=field.required)
            prepared.append((field, columns))
        return prepared

    def set_values(self, entity_type, entity_id, items, *, commit=True):
        if entity_type != "person" or self.dao.db.scalar(select(Person.id).where(Person.id == entity_id)) is None:
            raise NoCustomFieldException("Person not found")
        prepared = self.prepare_values(entity_type, items, entity_id)
        for field, columns in prepared:
            existing = self.dao.get_value(field.id, entity_type, entity_id)
            if columns == empty_value_columns():
                if existing is not None:
                    self.dao.delete_value(existing)
                continue
            if existing is None:
                existing = models.CustomFieldValue(field_id=field.id, entity_type=entity_type, entity_id=entity_id)
                self.dao.add_value(existing)
            for key, value in columns.items():
                setattr(existing, key, value)
        if commit:
            self.dao.db.commit()
        else:
            self.dao.db.flush()
        return self.values_for(entity_type, entity_id)

    def _validate_tab(self, tab_id, self_service):
        tab = self.dao.db.get(models.CustomFieldTab, tab_id) if tab_id else None
        if tab_id and tab is None:
            raise NoCustomFieldException("Custom field tab not found")
        if self_service != "hidden" and (tab is None or tab.sensitive):
            raise CustomFieldValidationError("Self-service is only available for non-sensitive tabs")

    def _validate_definition(self, field_type, options, default_value):
        if field_type not in FIELD_TYPES:
            raise CustomFieldValidationError(f"Unsupported custom field type '{field_type}'")
        option_values = [option.value for option in options] if options else []
        if len(option_values) > 100 or any(not value.strip() or len(value) > 120 for value in option_values):
            raise CustomFieldValidationError("Options must have non-empty values of at most 120 characters")
        if len(set(option_values)) != len(option_values):
            raise CustomFieldValidationError("Option values must be unique")
        if field_type in SELECT_TYPES and not option_values:
            raise CustomFieldValidationError("Select fields need at least one option")
        if default_value not in (None, ""):
            normalise_custom_value(field_type, default_value, option_values, required=False)

    def _option(self, option):
        return models.CustomFieldOption(
            value=option.value,
            label=option.label or option.value,
            display_order=getattr(option, "display_order", 0) or 0,
            active=getattr(option, "active", True),
        )

    def _definition(self, row):
        options = sorted(row.options, key=lambda option: (option.display_order, option.id or 0))
        return CustomFieldDefinitionView(
            id=row.id,
            tab_id=row.tab_id,
            self_service=row.self_service,
            revision=row.revision,
            name=row.name,
            description=row.description,
            field_type=row.field_type,
            required=row.required,
            active=row.active,
            display_order=row.display_order,
            default_value=row.default_value,
            entity_type=row.entity_type,
            options=[
                CustomFieldOptionView(
                    id=option.id,
                    value=option.value,
                    label=option.label,
                    display_order=option.display_order,
                    active=option.active,
                )
                for option in options
            ],
        )
