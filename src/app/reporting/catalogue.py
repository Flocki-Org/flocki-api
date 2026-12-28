"""Permission-filtered, typed dataset registry with explicit row grain."""
from dataclasses import dataclass, field as dataclass_field
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import Float, String, cast, func, literal, select, or_, and_, false, case, Date
from sqlalchemy.orm import aliased, selectinload
from src.app.i18n import tr
from src.app.access.service import scopes_for, is_superadmin
from src.app.customfields.policy import FieldAccess
from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldValue
from src.app.departments.models.database.models import Department
from src.app.departments.organisation import affiliations, appointments, audience_memberships
from src.app.ministry_tasks.models import TaskCard, TaskColumn
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User
from src.app.groups.models.database.models import Group
from src.app.people_flows.models import Flow, Run, Step
from src.app.people_flows.service import live

OPS = {
    "text": ["eq", "ne", "contains", "starts_with", "in", "is_set", "not_set"],
    "number": ["eq", "ne", "gt", "gte", "lt", "lte", "in", "is_set", "not_set"],
    "date": ["eq", "ne", "gt", "gte", "lt", "lte", "is_set", "not_set"],
    "datetime": ["eq", "ne", "gt", "gte", "lt", "lte", "is_set", "not_set"],
    "boolean": ["eq", "is_set", "not_set"],
}


@dataclass(frozen=True)
class Field:
    label: str
    type: str
    expression: object
    choices: tuple | None = None
    array_contains: object = None
    operator_override: tuple | None = None

    def operators(self):
        if self.operator_override is not None:
            return list(self.operator_override)
        if self.type=="multi":
            return ["any_of","all_of","none_of","is_set","not_set"]
        return ["eq", "ne", "in", "is_set", "not_set"] if self.choices is not None else OPS[self.type]

    def metadata(self, key):
        return dict(key=key, label=self.label if key.startswith("person.custom.") else tr(self.label), type=self.type, operators=self.operators(),
                    choices=[{"value":value,"label":label} for value,label in self.choices] if self.choices is not None else None)


@dataclass
class Dataset:
    key: str
    label: str
    grain: str
    query: object
    identity: object
    fields: dict
    defaults: list
    link: str | None = None
    link_id: object = None
    warnings: list = None
    relations: dict = dataclass_field(default_factory=dict)


@dataclass
class RelatedScope:
    label: str
    fields: dict
    query: object
    relations: dict = dataclass_field(default_factory=dict)

    def metadata(self, key):
        return dict(key=key, label=self.label if key.startswith("person.custom.") else tr(self.label),
                    fields=[f.metadata(k) for k,f in self.fields.items()])


def allowed(db, actor, permission):
    return bool(actor.enabled and "global" in scopes_for(db, actor.person_id, permission, user_id=actor.id))


def name(model):
    return func.trim(func.coalesce(model.preferred_name, model.first_name, "") + literal(" ") + func.coalesce(model.last_name, ""))


def days(db, as_of, column):
    if db.get_bind().dialect.name == "postgresql":
        return cast(func.extract("epoch", literal(as_of) - column), Float) / 86400
    return func.julianday(as_of) - func.julianday(column)


def local_due(db, run, step):
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy import literal_column
        calculated = cast(run.entered + (step.due_days * literal_column("INTERVAL '1 day'")) + literal_column("INTERVAL '2 hours'"), Date)
    else:
        calculated = func.date(run.entered, "+2 hours", func.printf("+%d days", step.due_days))
    return func.coalesce(run.deadline, case((step.due_days.is_not(None), calculated)))


def people_fields(db, actor):
    fields = {
        "person.name": Field("Name", "text", name(Person)),
        "person.membership": Field("Membership status", "text", Person.membership_status),
        "person.lifecycle": Field("Lifecycle status", "text", Person.lifecycle_status),
        "person.registered": Field("Registered date", "date", Person.registered_date),
        "person.joined": Field("Date joined", "date", Person.date_joined),
    }
    mapping = {"text": ("text", "value_text"), "number": ("number", "value_number"),
               "decimal": ("number", "value_decimal"), "date": ("date", "value_date"),
               "boolean": ("boolean", "value_bool"), "single_select": ("text", "value_text"), "multi_select": ("multi","value_json")}
    access = FieldAccess(db, SimpleNamespace(person_id=actor.person_id, user_id=actor.id))
    definitions = db.scalars(select(CustomFieldDefinition).where(
        CustomFieldDefinition.active.is_(True), CustomFieldDefinition.entity_type == "person").options(
            selectinload(CustomFieldDefinition.tab),selectinload(CustomFieldDefinition.options))).all()
    for definition in definitions:
        if not access.allows(definition) or definition.field_type not in mapping or not definition.tab or definition.tab.sensitive:
            continue
        kind, storage = mapping[definition.field_type]
        value = select(getattr(CustomFieldValue, storage)).where(
            CustomFieldValue.field_id == definition.id, CustomFieldValue.entity_type == "person",
            CustomFieldValue.entity_id == Person.id, CustomFieldValue.tenant_id == Person.tenant_id,
        ).correlate(Person).scalar_subquery()
        options=tuple((o.value,o.label+("" if o.active else " (retired)")) for o in sorted(definition.options,key=lambda o:(o.display_order,o.id))) if definition.field_type in ("single_select","multi_select") else None
        if kind=="multi":
            def contains(choice, expression=value):
                if db.get_bind().dialect.name=="postgresql":
                    from sqlalchemy.dialects.postgresql import JSONB
                    entries=func.jsonb_array_elements_text(cast(expression,JSONB)).table_valued("value").render_derived()
                else:
                    entries=func.json_each(expression).table_valued("value")
                return select(literal(1)).select_from(entries).where(entries.c.value==choice).correlate(Person).exists()
            fields[f"person.custom.{definition.id}"]=Field(definition.name,kind,value,options,contains)
        else:
            fields[f"person.custom.{definition.id}"] = Field(definition.name, kind, value, options)
    return fields


def choice_rows(db, statement):
    return tuple((key,label) for key,label in db.execute(statement.limit(500)))


def registry(db, actor, as_of, attendance=None, catalogue_only=False, requested_dataset=None):
    datasets = {}
    if allowed(db, actor, "people.view"):
        fields = people_fields(db, actor)
        datasets["people"] = Dataset("people", "People", "One row per active directory person",
            select(Person.id).where(*live), Person.id, fields, ["person.name", "person.lifecycle", "person.membership"], "/people/", Person.id)
    if allowed(db, actor, "people.view") and allowed(db, actor, "people_flows.view"):
        due = local_due(db, Run, Step)
        active = select(Run.id).join(Flow, Run.flow == Flow.id).join(Step, and_(Run.step == Step.id, Run.flow == Step.flow)).where(
            Run.person == Person.id, Run.tenant_id == Person.tenant_id, Run.status == "active", Flow.state != "draft")
        overdue = active.where(due < (as_of + timedelta(hours=2)).date())
        datasets["people"].fields["flow.has_overdue"] = Field("Has overdue follow-up", "boolean", overdue.correlate(Person).exists())
        datasets["people"].fields["flow.has_active"] = Field("Has active enrollment", "boolean", active.correlate(Person).exists())
        published_enrollment = select(Run.id).join(Flow,Run.flow==Flow.id).where(
            Run.person==Person.id,Run.tenant_id==Person.tenant_id,Flow.state!="draft")
        datasets["people"].fields["flow.has_enrollment"] = Field("Has any recorded flow enrollment","boolean",published_enrollment.correlate(Person).exists())
        # One correlated EXISTS per relation, never one EXISTS per predicate:
        # a person's separate flow enrollments cannot jointly satisfy it.
        published_flows = choice_rows(db, select(Flow.id,Flow.name).where(Flow.state!="draft").order_by(Flow.name,Flow.id))
        published_steps = choice_rows(db, select(Step.id,Flow.name+literal(" · ")+Step.name).join(
            Flow,Step.flow==Flow.id).where(Flow.state!="draft").order_by(Flow.name,Step.position,Step.id))
        datasets["people"].relations["active_flow"] = RelatedScope("Active published People Flow", {
            "flow.id":Field("Flow","number",Flow.id,published_flows),
            "flow.step_id":Field("Current step","number",Step.id,published_steps),
            "flow.age":Field("Days in current step","number",days(db,as_of,Run.entered)),
            "flow.due":Field("Due date","date",due),
            "flow.overdue":Field("Overdue","boolean",case((due < (as_of+timedelta(hours=2)).date(),True),else_=False)),
            "flow.assigned":Field("Assigned","boolean",func.coalesce(Run.assignee,Step.owner).is_not(None)),
        },active)
        manager=allowed(db, actor, "people_flows.manage")
        visible_flows=select(Flow.id,Flow.name)
        visible_steps=select(Step.id,Flow.name+literal(" · ")+Step.name).join(Flow,Step.flow==Flow.id)
        if not manager:
            visible_flows=visible_flows.where(Flow.state!="draft")
            visible_steps=visible_steps.where(Flow.state!="draft")
        flow_choices=choice_rows(db,visible_flows.order_by(Flow.name,Flow.id))
        step_choices=choice_rows(db,visible_steps.order_by(Flow.name,Step.position,Step.id))
        owner=func.coalesce(Run.assignee,Step.owner)
        owner_user=aliased(User)
        owner_group=aliased(Group)
        fields = {
            "flow.id": Field("Choose flow", "number", Flow.id, flow_choices),
            "flow.step_id": Field("Choose step", "number", Step.id, step_choices),
            "flow.owner": Field("Current owner", "text", case((owner_user.id.is_not(None),
                func.trim(func.coalesce(owner_user.first_name,"")+literal(" ")+func.coalesce(owner_user.last_name,""))),
                (owner_group.id.is_not(None),owner_group.name))),
            "person.name": Field("Person", "text", name(Person)),
            "flow.name": Field("Flow", "text", Flow.name),
            "flow.step": Field("Step", "text", Step.name),
            "flow.status": Field("Status", "text", Run.status),
            "flow.entered": Field("Entered step (UTC)", "datetime", Run.entered),
            "flow.age": Field("Days in step", "number", case((Run.status == "active", days(db, as_of, Run.entered)))),
            "flow.due": Field("Due date", "date", due),
            "flow.assigned": Field("Assigned", "boolean", func.coalesce(Run.assignee, Step.owner).is_not(None)),
            "flow.overdue": Field("Overdue", "boolean", case((and_(Run.status == "active", due < (as_of + timedelta(hours=2)).date()), True), else_=False)),
        }
        q = select(Run.id).join(Person, Run.person == Person.id).join(Flow, Run.flow == Flow.id).join(
            Step, and_(Run.step == Step.id, Run.flow == Step.flow)).outerjoin(owner_user,owner==literal("user:")+cast(owner_user.id,String)).outerjoin(
            owner_group,owner==literal("group:")+cast(owner_group.id,String)).where(*live)
        if not manager:
            q = q.where(Flow.state != "draft")
        datasets["flows"] = Dataset("flows", "People Flows", "One row per flow enrollment", q, Run.id, fields,
            ["person.name", "flow.name", "flow.step", "flow.age", "flow.due"], "/people/", Person.id)
    if "people" in datasets and allowed(db,actor,"groups.view"):
        # Only users with complete global group visibility may assert that a
        # person is NOT in a group. Resolve automatic container groups by the
        # organization service, deduplicating roll-up membership.
        group_choices = choice_rows(db,select(Group.id,Group.name).where(
            Group.status=="active",Group.archived_at.is_(None)).order_by(Group.name,Group.id))
        audience = audience_memberships().subquery()
        q_group = select(audience.c.group_id).select_from(audience).join(
            Group,Group.id==audience.c.group_id).where(audience.c.person_id==Person.id,
            Group.status=="active",Group.archived_at.is_(None),Group.tenant_id==Person.tenant_id)
        datasets["people"].relations["group_membership"] = RelatedScope("Current group membership", {
            "group.id":Field("Group","number",Group.id,group_choices,
                             operator_override=("eq","in")),
        },q_group)
    assignee = aliased(Person)
    q = select(TaskCard.id).join(TaskColumn, and_(TaskCard.column_id == TaskColumn.id,
            TaskCard.ministry_id == TaskColumn.ministry_id)).join(Department, TaskCard.ministry_id == Department.id).outerjoin(
            assignee, TaskCard.assignee_person_id == assignee.id).where(Department.active.is_(True), Department.tasks_enabled.is_(True))
    visible_board=and_(Department.active.is_(True),Department.tasks_enabled.is_(True))
    if not (allowed(db, actor, "departments.view") or allowed(db, actor, "departments.edit")):
        aff = affiliations()
        visible_board=and_(visible_board,or_(Department.id.in_(select(aff.c.department_id).where(aff.c.person_id == actor.person_id)),
                      Department.id.in_(appointments(actor.person_id))) if actor.person_id else false())
    q=q.where(visible_board)
    board_choices=choice_rows(db,select(Department.id,Department.name).where(visible_board).order_by(Department.name))
    column_choices=choice_rows(db,select(TaskColumn.id,Department.name+literal(" · ")+TaskColumn.name)
        .join(Department,TaskColumn.ministry_id==Department.id).where(visible_board).order_by(Department.name,TaskColumn.position))
    assignee_choices=choice_rows(db,q.with_only_columns(assignee.id,name(assignee),maintain_column_froms=True).where(assignee.id.is_not(None)).distinct().order_by(name(assignee),assignee.id))
    fields = {
        "task.assignee_id":Field("Choose assignee","number",assignee.id,assignee_choices),
        "task.ministry_id":Field("Choose ministry","number",Department.id,board_choices),
        "task.column_id":Field("Choose board column","number",TaskColumn.id,column_choices),
        "task.title": Field("Task", "text", TaskCard.title),
        "task.ministry": Field("Ministry", "text", Department.name),
        "task.column": Field("Column", "text", TaskColumn.name),
        "task.completed": Field("Completed", "boolean", TaskColumn.marks_completed),
        "task.assignee": Field("Assignee", "text", case((assignee.id.is_not(None), name(assignee)))),
        "task.entered": Field("Entered column (UTC)", "datetime", TaskCard.column_entered_at),
        "task.age": Field("Days in column", "number", days(db, as_of, TaskCard.column_entered_at)),
        "task.updated": Field("Last updated (UTC)", "datetime", TaskCard.updated_at),
        "task.due": Field("Due date", "date", TaskCard.due_on),
        "task.overdue": Field("Overdue", "boolean", case((and_(TaskColumn.marks_completed.is_(False),
              TaskCard.due_on < (as_of + timedelta(hours=2)).date()), True), else_=False)),
    }
    datasets["tasks"] = Dataset("tasks", "Ministry Tasks", "One row per task in accessible boards", q, TaskCard.id, fields,
        ["task.title", "task.ministry", "task.column", "task.assignee", "task.age", "task.due"], "/ministries/", Department.id)
    # Whole-series attendance absence analytics require administrator-level
    # register access, not one occurrence's recording assignment.
    if "people" in datasets and is_superadmin(db, actor.person_id):
        from .attendance import person_metrics, attendance_metadata, meeting_dataset, first_visit_dataset
        if catalogue_only or attendance is not None and requested_dataset=="visitors":
            datasets["visitors"]=first_visit_dataset(db,attendance,as_of,datasets["people"],catalogue_only=catalogue_only)
        if attendance is not None and requested_dataset not in ("meetings","visitors"):
            afields, population, warnings = person_metrics(db, attendance, as_of)
        elif catalogue_only:
            afields, population, warnings = attendance_metadata(), literal(True), []
        else:
            afields = None
        if afields is not None:
            base = datasets["people"]
            attendance_fields = {k:v for k,v in base.fields.items() if k in ("person.name", "person.lifecycle", "flow.has_overdue", "flow.has_active")}
            attendance_fields.update(afields)
            defaults = ["person.name", "attendance.present", "attendance.absent", "attendance.apologies", "attendance.usable"]
            datasets["attendance"] = Dataset("attendance", "Attendance by person", "One row per eligible person in the selected series",
                base.query.where(population), Person.id, attendance_fields, defaults, "/people/", Person.id, warnings, base.relations)
            base.fields.update(afields)
            base.query = base.query.where(population)
            base.warnings = warnings
        if catalogue_only or attendance is not None and requested_dataset=="meetings":
            datasets["meetings"]=meeting_dataset(db,attendance,as_of,catalogue_only=catalogue_only)
    return datasets
