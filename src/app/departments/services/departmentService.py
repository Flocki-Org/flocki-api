from typing import Optional

from fastapi import Depends
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.app.departments.icons import MinistryIcon
from src.app.departments.ministry_types import SERVICE_LEADING, BIBLE_STUDY, BUILTIN_TYPES, clean_label, custom_key, shown_in_main_menu
from src.app.departments.daos.departmentDAO import DepartmentDAO
from src.app.departments.daos.roleDAO import RoleDAO
from src.app.departments.models.database import models
from src.app.events.ministry_links import ministry_type_ids
from src.app.groups.daos.groupDAO import GroupDAO
from src.app.groups.models.database.models import Group
from src.app.people.daos.peopleDAO import PeopleDAO
from src.app.people.services.peopleService import NoPersonException


class NoDepartmentException(Exception):
    pass


class DepartmentCycleException(Exception):
    pass


class DepartmentInUseException(Exception):
    pass


class MinistryTypeInput(BaseModel):
    ministry_type: Optional[str] = None
    custom_type_label: Optional[str] = Field(None, max_length=100)

    @model_validator(mode="after")
    def check_type(self):
        if self.ministry_type is not None and self.ministry_type not in {*BUILTIN_TYPES, "custom"}:
            raise ValueError("Choose a predefined or custom ministry type")
        if self.ministry_type == "custom":
            self.custom_type_label = clean_label(self.custom_type_label or "")
            if not self.custom_type_label:
                raise ValueError("Enter a custom type name")
            if len(self.custom_type_label) > 100:
                raise ValueError("Use no more than 100 characters for the custom type")
            if any(self.custom_type_label.casefold() == label.casefold() for label in BUILTIN_TYPES.values()):
                raise ValueError("Choose the existing predefined type instead")
        elif self.custom_type_label is not None:
            raise ValueError("Choose Custom type to provide a custom type name")
        return self


class DepartmentInput(MinistryTypeInput):
    apply_role_defaults: bool = False
    icon: MinistryIcon | None = None
    show_in_main_menu: bool | None = None
    address_map_enabled: bool = False
    roster_enabled: bool = False
    events_enabled: bool = True
    tasks_enabled: Optional[bool] = None
    name: str
    description: Optional[str] = None
    parent_id: Optional[int] = None
    active: bool = True
    leader_person_id: Optional[int] = None
    group_names: list[str] = Field(default_factory=list)

    model_config = ConfigDict(
        json_schema_extra={"example": {"name": "Worship Ministry", "leader_person_id": 1, "group_names": ["Band"]}}
    )


class DepartmentUpdate(MinistryTypeInput):
    icon: MinistryIcon | None = None
    address_map_enabled: bool = False
    roster_enabled: bool = False
    events_enabled: Optional[bool] = None
    tasks_enabled: Optional[bool] = None
    show_in_main_menu: Optional[bool] = None
    name: Optional[str] = None
    description: Optional[str] = None
    parent_id: Optional[int] = None
    active: Optional[bool] = None


class DepartmentPersonInput(BaseModel):
    person_id: int
    notes: Optional[str] = None


class DepartmentGroupInput(BaseModel):
    rosterable: bool = True
    group_id: Optional[int] = None
    name: Optional[str] = None
    description: Optional[str] = None


class MinistryImageRef(BaseModel):
    id: int


class MinistryPersonView(BaseModel):
    person_id: int
    first_name: str
    last_name: str
    external_image_url: Optional[str] = None
    profile_image: Optional[MinistryImageRef] = None


class MinistryGroupMemberView(BaseModel):
    person_id: int
    first_name: str
    last_name: str
    role: Optional[str] = None
    external_image_url: Optional[str] = None
    profile_image: Optional[MinistryImageRef] = None


class MinistryGroupView(BaseModel):
    automatic: bool = False
    rosterable: bool = True
    id: int
    name: str
    status: str
    member_count: int = 0
    members: list[MinistryGroupMemberView] = Field(default_factory=list)


class DepartmentView(BaseModel):
    access_configured: bool = False
    icon: MinistryIcon | None = None
    ministry_type: Optional[str] = None
    ministry_type_label: Optional[str] = None
    address_map_enabled: bool = False
    roster_enabled: bool = False
    events_enabled: bool = True
    tasks_enabled: bool = False
    show_in_main_menu: bool = False
    id: int
    name: str
    description: Optional[str] = None
    parent_id: Optional[int] = None
    active: bool = True
    child_ids: list[int] = []
    leaders: list[MinistryPersonView] = Field(default_factory=list)
    groups: list[MinistryGroupView] = Field(default_factory=list)
    members: list[MinistryPersonView] = Field(default_factory=list)
    group_count: int = 0
    event_type_ids: list[int] = Field(default_factory=list)


class MinistryEventTypesInput(BaseModel):
    event_type_ids: list[int] = Field(max_length=200)


class MinistryEventTypeView(BaseModel):
    id: int
    name: str
    colour: Optional[str] = None
    active: bool = True
    default_link: bool = False


class PersonMinistryLink(BaseModel):
    department_id: int
    name: str
    responsibilities: list[str]


class PersonMinistryInvolvement(BaseModel):
    ministries: list[PersonMinistryLink] = Field(default_factory=list)


def _person_photo(person):
    images = list(getattr(person, "profile_images", None) or [])
    latest = max(images, key=lambda row: row.id or 0, default=None)
    image = getattr(latest, "image", None) if latest is not None else None
    profile_image = MinistryImageRef(id=image.id) if image is not None and getattr(image, "id", None) is not None else None
    return {
        "external_image_url": getattr(person, "external_image_url", None),
        "profile_image": profile_image,
    }


class DepartmentService:
    def __init__(self, department_dao: DepartmentDAO = Depends(DepartmentDAO),
                 people_dao: PeopleDAO = Depends(PeopleDAO), group_dao: GroupDAO = Depends(GroupDAO),
                 role_dao: RoleDAO = Depends(RoleDAO)):
        self.department_dao = department_dao
        self.people_dao = people_dao
        self.group_dao = group_dao
        self.role_dao = role_dao

    def list_departments(self, include_inactive=False):
        rows = self.department_dao.list_departments(include_inactive)
        return [self._view(row, rows) for row in rows]

    def get(self, department_id):
        department = self._require(department_id)
        return self._view(department, self.department_dao.list_departments(include_inactive=True))

    def type_choices(self):
        used = set(self.department_dao.db.scalars(select(models.Department.ministry_key)))
        return [{"key": key, "label": label, "in_use": key in used} for key, label in BUILTIN_TYPES.items()]

    def _save_typed(self, operation, department):
        db = self.department_dao.db
        key = department.ministry_key
        try:
            return operation(department)
        except IntegrityError:
            db.rollback()
            if db.scalar(select(models.Department.id).where(models.Department.ministry_key == key)):
                raise DepartmentInUseException("A ministry already uses this type. Open that ministry instead.") from None
            raise

    def create(self, payload: DepartmentInput, actor=None):
        self._validate_parent(None, payload.parent_id)
        if payload.leader_person_id and self.people_dao.get_person_by_id(payload.leader_person_id) is None:
            raise NoPersonException(f"No person with the following ID: {payload.leader_person_id}")
        label = (payload.custom_type_label if payload.ministry_type == "custom" else
                 clean_label(payload.name)[:100] if payload.ministry_type is None else None)
        key = custom_key(label) if label is not None else payload.ministry_type
        if label and any(clean_label(other.custom_type_label or "").casefold() == label.casefold()
                         for other in self.department_dao.list_departments(True)):
            raise DepartmentInUseException("This custom type already exists")
        if payload.apply_role_defaults:
            from src.app.access.ministry import initialise_mapping
            initialise_mapping(self.department_dao.db, key, actor)
        department = models.Department(
            name=payload.name.strip(),
            icon=payload.icon,
            ministry_key=key,
            custom_type_label=label,
            show_in_main_menu=payload.show_in_main_menu,
            address_map_enabled=payload.address_map_enabled,
            roster_enabled=payload.roster_enabled if "roster_enabled" in payload.model_fields_set else key == SERVICE_LEADING,
            events_enabled=payload.events_enabled,
            tasks_enabled=payload.tasks_enabled if payload.tasks_enabled is not None else key == "maintenance",
            description=payload.description,
            parent_id=payload.parent_id,
            active=payload.active,
        )
        created = self._save_typed(self.department_dao.add, department)
        from src.app.events.ministry_links import link_defaults_for_ministry
        link_defaults_for_ministry(self.department_dao.db, created.id, created.ministry_key)
        if created.tasks_enabled:
            from src.app.ministry_tasks.service import ensure_board
            ensure_board(self.department_dao.db, created.id)
        self.department_dao.db.commit()
        if payload.leader_person_id:
            self._grant_leader(created, payload.leader_person_id)
        for raw_name in payload.group_names:
            name = (raw_name or "").strip()
            if name:
                self.group_dao.add(Group(
                    name=name,
                    status="active",
                    department_id=created.id,
                ))
        return self.get(created.id)

    def update(self, department_id, payload: DepartmentUpdate):
        department = self._require(department_id)
        data = payload.model_dump(exclude_unset=True)
        if "parent_id" in data:
            self._validate_parent(department_id, data["parent_id"])
        new_type = data.pop("ministry_type", None)
        label = data.pop("custom_type_label", None)
        if new_type:
            from src.app.rosters.models import DutyAssignment
            next_key = custom_key(label) if label is not None else new_type
            if label is not None and department.ministry_key.startswith("custom:"):
                next_key = department.ministry_key
                if any(clean_label(other.custom_type_label or "").casefold() == label.casefold()
                       for other in self.department_dao.list_departments(True) if other.id != department.id):
                    raise DepartmentInUseException("This custom type already exists")
            if (next_key != department.ministry_key and SERVICE_LEADING in (next_key, department.ministry_key)
                    and self.department_dao.db.scalar(select(DutyAssignment.id).where(
                        DutyAssignment.department_id == department.id).limit(1))):
                raise DepartmentInUseException("Keep the ministry type for existing roster history")
            department.ministry_key = next_key
            department.custom_type_label = label
        if department.ministry_key == SERVICE_LEADING and (
                data.get("active") is False or data.get("roster_enabled") is False and department.roster_enabled):
            from src.app.rosters.models import DutyAssignment
            from src.app.events.models.database.models import EventOccurrence
            from datetime import date
            from sqlalchemy import func, and_
            if self.department_dao.db.scalar(select(DutyAssignment.id).outerjoin(EventOccurrence, and_(
                EventOccurrence.series_id == DutyAssignment.service_series_id,
                EventOccurrence.original_date == DutyAssignment.service_original_date)).where(
                    DutyAssignment.department_id == department.id, DutyAssignment.state != "cancelled",
                    func.coalesce(EventOccurrence.moved_to_date, DutyAssignment.service_original_date) >= date.today()
                ).limit(1)):
                raise DepartmentInUseException("Cancel upcoming leader duties before disabling this roster")
        for key, value in data.items():
            setattr(department, key, value)
        saved = self._save_typed(self.department_dao.save, department)
        if saved.tasks_enabled:
            from src.app.ministry_tasks.service import ensure_board
            ensure_board(self.department_dao.db, saved.id)
            self.department_dao.db.commit()
        return self._view(saved, self.department_dao.list_departments(True))

    def delete(self, department_id):
        department = self._require(department_id)
        if self.department_dao.child_count(department_id):
            raise DepartmentInUseException("Move or remove child departments first")
        if self.department_dao.people(department_id) or self.department_dao.groups(department_id):
            raise DepartmentInUseException("Remove people and groups from this ministry first")
        groups = self.role_dao.groups_for_department(department_id)
        if any(not g.automatic for g in groups):
            raise DepartmentInUseException("Remove groups from this ministry first")
        role = self.role_dao.get_ministry_leader_role(department_id)
        if role and self.role_dao.assignments_for_role(role.id):
            raise DepartmentInUseException("Remove ministry leaders first")
        if role:
            self.role_dao.delete_role(role)
        from src.app.events.ministry_links import replace_for_ministry
        replace_for_ministry(self.department_dao.db, department_id, ())
        for group in groups:
            self.department_dao.db.delete(group)
        self.department_dao.delete(department)

    def add_leader(self, department_id, payload: DepartmentPersonInput):
        department = self._require(department_id)
        if self.people_dao.get_person_by_id(payload.person_id) is None:
            raise NoPersonException(f"No person with the following ID: {payload.person_id}")
        self._grant_leader(department, payload.person_id)
        return self.get(department_id)

    def remove_leader(self, department_id, person_id):
        self._require(department_id)
        role = self.role_dao.get_ministry_leader_role(department_id)
        link = self.role_dao.assignment(role.id, person_id, "ministry") if role else None
        if link is None:
            raise NoPersonException("That person is not a leader of this ministry")
        self.role_dao.delete_assignment(link)
        return self.get(department_id)

    def add_person(self, department_id, payload: DepartmentPersonInput):
        ministry = self._require(department_id)
        from src.app.departments.ministry_types import GROUP_IDENTITIES
        if ministry.ministry_key in GROUP_IDENTITIES:
            raise DepartmentInUseException("Add this person to a ministry group")
        if ministry.ministry_key == BIBLE_STUDY:
            raise DepartmentInUseException("Add this person to a Bible Study group")
        if self.people_dao.get_person_by_id(payload.person_id) is None:
            raise NoPersonException(f"No person with the following ID: {payload.person_id}")
        if self.department_dao.person_link(department_id, payload.person_id):
            raise DepartmentInUseException("That person is already in this department")
        self.department_dao.add_person(models.DepartmentPerson(
            department_id=department_id,
            person_id=payload.person_id,
            notes=payload.notes,
        ))
        return self.get(department_id)

    def remove_person(self, department_id, person_id):
        link = self.department_dao.person_link(department_id, person_id)
        if link is None:
            raise NoPersonException("That person is not in this department")
        self.department_dao.delete_person(link)
        return self.get(department_id)

    def add_group(self, department_id, payload: DepartmentGroupInput):
        self._require(department_id)
        name = (payload.name or "").strip()
        if name:
            self.group_dao.add(Group(
                name=name,
                description=payload.description,
                status="active",
                rosterable=payload.rosterable,
                department_id=department_id,
            ))
            return self.get(department_id)
        if payload.group_id is None:
            raise DepartmentInUseException("Choose a group or give the new group a name")
        group = self.group_dao.get(payload.group_id)
        if group is None:
            raise NoDepartmentException("Group does not exist")
        if group.automatic:
            raise DepartmentInUseException("This group is managed automatically")
        if group.department_id and group.department_id != department_id:
            raise DepartmentInUseException("That group already belongs to another ministry")
        group.department_id = department_id
        self.group_dao.save(group)
        return self.get(department_id)

    def remove_group(self, department_id, group_id):
        self._require(department_id)
        group = self.group_dao.get(group_id)
        if group and group.automatic:
            raise DepartmentInUseException("This group is managed automatically")
        link = self.department_dao.group_link(department_id, group_id)
        if (group is None or group.department_id != department_id) and link is None:
            raise NoDepartmentException("That group is not in this ministry")
        if group is not None and group.department_id == department_id:
            group.department_id = None
            self.group_dao.save(group)
        if link is not None:
            self.department_dao.delete_group(link)
        return self.get(department_id)

    def ministries_for_person(self, person_id):
        if self.people_dao.get_person_by_id(person_id) is None:
            raise NoPersonException(f"No person with the following ID: {person_id}")
        from src.app.departments.organisation import functions

        by_ministry = {}
        for item in functions(self.department_dao.db, person_id):
            mid = item["department_id"]
            link = by_ministry.setdefault(mid, PersonMinistryLink(
                department_id=mid, name=item["ministry"], responsibilities=[],
            ))
            label = {"leader": "Coordinator", "group_lead": "Group leader"}.get(
                item["position"], item["identity_label"] or "Member"
            )
            if label not in link.responsibilities:
                link.responsibilities.append(label)
        return PersonMinistryInvolvement(ministries=list(by_ministry.values()))

    def _require(self, department_id):
        department = self.department_dao.get(department_id)
        if department is None:
            raise NoDepartmentException("Department does not exist")
        return department

    def _validate_parent(self, department_id, parent_id):
        if parent_id is None:
            return
        if department_id is not None and parent_id == department_id:
            raise DepartmentCycleException("A department cannot be its own parent")
        seen = set()
        current = parent_id
        while current is not None:
            if current in seen or current == department_id:
                raise DepartmentCycleException("That parent would create a cycle")
            seen.add(current)
            parent = self.department_dao.get(current)
            if parent is None:
                raise NoDepartmentException("Parent department does not exist")
            current = parent.parent_id

    def _grant_leader(self, department, person_id):
        role = self._ensure_leader_role(department)
        if self.role_dao.assignment(role.id, person_id, "ministry"):
            raise DepartmentInUseException("That person already holds this ministry's leader role")
        self.role_dao.add_assignment(models.RoleAssignment(
            role_id=role.id,
            person_id=person_id,
            scope_key="ministry",
        ))

    def _ensure_leader_role(self, department):
        existing = self.role_dao.get_ministry_leader_role(department.id)
        if existing is not None:
            return existing
        role = models.AppRole(
            name=self._unique_role_name(f"{department.name.strip()} Leader"),
            kind="ministry_leader",
            department_id=department.id,
        )
        return self.role_dao.add_role(role)

    def _unique_role_name(self, name, ignore_id=None):
        cleaned = (name or "").strip()
        if not cleaned:
            raise DepartmentInUseException("A role needs a name")
        other = self.role_dao.get_role_by_name(cleaned)
        if other is not None and other.id != ignore_id:
            raise DepartmentInUseException("A role with that name already exists")
        return cleaned

    def _view(self, department, rows):
        role = self.role_dao.get_ministry_leader_role(department.id)
        leaders = []
        if role is not None:
            for assignment in self.role_dao.assignments_for_role(role.id):
                person = assignment.person
                if person is None:
                    continue
                leaders.append(MinistryPersonView(
                    person_id=person.id,
                    first_name=person.first_name or "",
                    last_name=person.last_name or "",
                    **_person_photo(person),
                ))
        groups = self.role_dao.groups_for_department(department.id)
        groups.sort(key=lambda group: not group.automatic)
        members_by_group: dict[int, list[MinistryGroupMemberView]] = {}
        for membership in self.role_dao.members_for_groups([group.id for group in groups]):
            person = membership.person
            if person is None:
                continue
            members_by_group.setdefault(membership.group_id, []).append(MinistryGroupMemberView(
                person_id=person.id,
                first_name=person.first_name or "",
                last_name=person.last_name or "",
                role="Leader" if membership.role and membership.role.designation == "main-leader" else None,
                **_person_photo(person),
            ))
        for people in members_by_group.values():
            people.sort(key=lambda member: (member.last_name.lower(), member.first_name.lower()))
        active_members = {
            member.person_id: MinistryPersonView(**member.model_dump(exclude={"role"}))
            for group in groups if not group.automatic and group.status == "active" and not group.archived_at
            for member in members_by_group.get(group.id, [])
        }
        for group in groups:
            if group.automatic and group.status == "active":
                members_by_group[group.id] = [MinistryGroupMemberView(**person.model_dump()) for person in
                    sorted(active_members.values(), key=lambda p: (p.last_name.lower(), p.first_name.lower(), p.person_id))]
        from src.app.access.models import MinistryPolicy
        return DepartmentView(
            access_configured=bool(department.ministry_key and self.department_dao.db.get(MinistryPolicy, department.ministry_key)),
            id=department.id,
            name=department.name,
            icon=department.icon,
            description=department.description,
            parent_id=department.parent_id,
            active=department.active,
            show_in_main_menu=shown_in_main_menu(department),
            ministry_type=department.ministry_key,
            ministry_type_label=BUILTIN_TYPES.get(department.ministry_key, department.custom_type_label),
            address_map_enabled=department.address_map_enabled is True,
            roster_enabled=department.roster_enabled is True,
            events_enabled=department.events_enabled is not False,
            tasks_enabled=department.tasks_enabled is True,
            child_ids=[row.id for row in rows if row.parent_id == department.id],
            leaders=leaders,
            groups=[
                MinistryGroupView(
                    id=group.id,
                    name=group.name,
                    status=group.status,
                    automatic=group.automatic,
                    rosterable=group.rosterable,
                    member_count=len(members_by_group.get(group.id, [])),
                    members=members_by_group.get(group.id, []),
                )
                for group in groups
            ],
            members=sorted(active_members.values(), key=lambda p: (p.last_name.lower(), p.first_name.lower(), p.person_id)),
            group_count=len(groups),
            event_type_ids=sorted(ministry_type_ids(self.department_dao.db, department.id)),
        )

    def event_types(self, department_id):
        from src.app.events.models.database.models import EventType
        from src.app.events.ministry_links import DEFAULTS
        department = self._require(department_id)
        ids = ministry_type_ids(self.department_dao.db, department_id)
        rows = self.department_dao.db.scalars(select(EventType).where(EventType.id.in_(ids))
                                              .order_by(EventType.display_order, EventType.name)) if ids else []
        return [MinistryEventTypeView(
            id=row.id, name=row.name, colour=row.colour, active=bool(row.active),
            default_link=department.ministry_key in DEFAULTS.get(row.seed_key, ()),
        ) for row in rows]

    def set_event_types(self, department_id, payload: MinistryEventTypesInput):
        from src.app.events.models.database.models import EventType
        from src.app.events.ministry_links import replace_for_ministry
        self._require(department_id)
        db = self.department_dao.db
        wanted = set(payload.event_type_ids)
        if len(set(db.scalars(select(EventType.id).where(EventType.id.in_(wanted))))) != len(wanted):
            raise NoDepartmentException("Event type does not exist")
        replace_for_ministry(db, department_id, wanted)
        db.commit()
        return self.event_types(department_id)
