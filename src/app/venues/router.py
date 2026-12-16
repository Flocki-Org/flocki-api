from io import BytesIO

from fastapi import APIRouter, Depends, HTTPException, Query, Response, UploadFile
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import func, select

from src.app.access.group_scope import administered_groups, study_groups, study_people
from src.app.database import get_db
from src.app.events.permissions import has_global, require_permission
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.people.models.database.models import Person
from src.app.sermons.access import get_sermon_actor
from src.app.venues.models import Venue, VenueImage, group_venues
from src.app.venues.service import church_venue, home_address, online_venue, venue_view
from src.app.venues.types import VenueInput, VenueView

router = APIRouter(prefix="/venues", tags=["Venues"])
CATALOGUE = ("church.view", "church.edit", "groups.view", "groups.create", "groups.edit",
             "events.view", "events.create", "events.edit")
MAX_IMAGE_UPLOAD = 4 * 1024 * 1024
IMAGE_TYPES = {"image/png", "image/jpeg", "image/webp"}
IMAGE_FORMATS = {"PNG", "JPEG", "WEBP"}


def _group_privileges(db, actor):
    return study_groups(db, actor.person_id) | administered_groups(db, actor.person_id)


def _catalogue_group(db, actor, group_id):
    global_access = any(has_global(db, actor, permission) for permission in CATALOGUE)
    if not global_access and group_id not in _group_privileges(db, actor):
        raise HTTPException(403, "Venue access required")
    if group_id is None:
        return None
    group = db.get(Group, group_id)
    if group is None:
        raise HTTPException(404, "Group not found")
    return group


def _group_editor(db, actor, group_id):
    if group_id is None:
        require_permission(db, actor, "church.edit")
        return None
    if not has_global(db, actor, "groups.edit") and group_id not in _group_privileges(db, actor):
        raise HTTPException(403, "Group venue editing permission required")
    row = db.get(Group, group_id)
    if row is None or row.status != "active":
        raise HTTPException(404, "Active group not found")
    return row


def _address_scope(db, actor, group=None):
    if has_global(db, actor, "addresses.view"):
        return None  # Any person's address is allowed.
    if group is None or group.id not in study_groups(db, actor.person_id):
        return set()
    return set(db.scalars(select(GroupMembership.person_id).where(
        GroupMembership.group_id == group.id, GroupMembership.status == "active"
    )))


def _may_use_home(db, actor, person_id):
    return has_global(db, actor, "addresses.view") or person_id in study_people(db, actor.person_id)


@router.get("", response_model=list[VenueView])
def venues(group_id: int | None = Query(None, gt=0), db=Depends(get_db), actor=Depends(get_sermon_actor)):
    group = _catalogue_group(db, actor, group_id)
    query = select(Venue)
    if group is not None:
        query = query.join(group_venues, group_venues.c.venue_id == Venue.id).where(group_venues.c.group_id == group.id)
    global_addresses = has_global(db, actor, "addresses.view")
    scoped_people = set() if global_addresses else study_people(db, actor.person_id)
    result = [church_venue(db)]
    if group is None or group.allow_online_venue:
        result.append(online_venue())
    for row in db.scalars(query.order_by(Venue.name, Venue.id)):
        can_read = global_addresses or row.person_id in scoped_people
        # Avoid exposing household labels through a church-wide picker.
        if row.address_source == "person" and not can_read and group is None:
            continue
        result.append(venue_view(db, row, read_home=can_read))
    return result


@router.get("/people")
def venue_people(search: str = Query(min_length=2, max_length=100), group_id: int | None = Query(None, gt=0),
                 db=Depends(get_db), actor=Depends(get_sermon_actor)):
    group = _group_editor(db, actor, group_id)
    allowed = _address_scope(db, actor, group)
    if allowed == set():
        raise HTTPException(403, "Address access required")
    term = search.casefold().split()
    if not term:
        return []
    full_name = func.lower(func.coalesce(Person.first_name, "") + " " + func.coalesce(Person.last_name, ""))
    criteria = [Person.archived_at.is_(None), *(full_name.contains(word, autoescape=True) for word in term)]
    if allowed is not None:
        criteria.append(Person.id.in_(allowed))
    people = db.scalars(select(Person).where(*criteria).order_by(Person.last_name, Person.first_name, Person.id).limit(30))
    return [
        {"id": person.id, "name": " ".join(filter(None, (person.first_name, person.last_name))), "address": address}
        for person in people if (address := home_address(db, person.id))
    ]


def save_venue(db, actor, payload, row=None, group=None):
    allowed = _address_scope(db, actor, group)
    if row is not None and row.address_source == "person" and allowed is not None and row.person_id not in allowed:
        raise HTTPException(403, "Address access required")
    if payload.address_source == "person":
        if allowed is not None and payload.person_id not in allowed:
            raise HTTPException(403, "Address access required")
        if not home_address(db, payload.person_id):
            raise HTTPException(422, "That person does not have a current home address")
    if row is None:
        row = Venue(owner_group_id=group.id if group else None)
        db.add(row)
    for key, value in payload.model_dump().items():
        setattr(row, key, value)
    if group is not None:
        if len(group.venues) >= 100:
            raise HTTPException(409, "This group already has 100 venues")
        group.venues.append(row)
    db.commit()
    return venue_view(db, row, read_home=True)


@router.post("", status_code=201, response_model=VenueView)
def create_venue(payload: VenueInput, group_id: int | None = Query(None, gt=0),
                 db=Depends(get_db), actor=Depends(get_sermon_actor)):
    group = _group_editor(db, actor, group_id)
    return save_venue(db, actor, payload, group=group)


@router.put("/{venue_id}", response_model=VenueView)
def edit_venue(venue_id: int, payload: VenueInput, db=Depends(get_db), actor=Depends(get_sermon_actor)):
    _group_editor(db, actor, None)
    row = db.get(Venue, venue_id)
    if row is None:
        raise HTTPException(404, "Venue not found")
    return save_venue(db, actor, payload, row)


def _resize_image(raw):
    try:
        with Image.open(BytesIO(raw)) as image:
            if image.format not in IMAGE_FORMATS or image.width * image.height > 24_000_000:
                raise HTTPException(422, "Upload a JPEG, PNG or WebP image up to 24 megapixels")
            normal = ImageOps.exif_transpose(image).convert("RGB")
            normal.thumbnail((1200, 900))
            result = BytesIO()
            normal.save(result, "WEBP", quality=82)
            return result.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError) as exc:
        raise HTTPException(422, "Upload a valid JPEG, PNG or WebP image") from exc


@router.post("/{venue_id}/image", response_model=VenueView)
async def upload_venue_image(venue_id: int, file: UploadFile, group_id: int | None = Query(None, gt=0),
                             db=Depends(get_db), actor=Depends(get_sermon_actor)):
    group = _group_editor(db, actor, group_id)
    row = db.get(Venue, venue_id)
    if row is None or (group is not None and (row.owner_group_id != group.id or row not in group.venues)):
        raise HTTPException(404, "Venue not found")
    read_home = _may_use_home(db, actor, row.person_id)
    if row.address_source == "person" and not read_home:
        raise HTTPException(403, "Address access required")
    if file.content_type not in IMAGE_TYPES:
        raise HTTPException(415, "Upload a JPEG, PNG or WebP image")
    raw = await file.read(MAX_IMAGE_UPLOAD + 1)
    if len(raw) > MAX_IMAGE_UPLOAD:
        raise HTTPException(413, "The image exceeds 4 MB")
    db.merge(VenueImage(venue_id=row.id, data=_resize_image(raw)))
    row.has_image = True
    db.commit()
    return venue_view(db, row, read_home=read_home)


@router.get("/{venue_id}/image")
def venue_image(venue_id: int, group_id: int | None = Query(None, gt=0),
                db=Depends(get_db), actor=Depends(get_sermon_actor)):
    group = _catalogue_group(db, actor, group_id)
    row = db.get(Venue, venue_id)
    if row is None or (group is not None and row not in group.venues) or (
        row.address_source == "person" and not _may_use_home(db, actor, row.person_id)
    ):
        raise HTTPException(404, "Venue image not found")
    image = db.get(VenueImage, venue_id)
    if image is None:
        raise HTTPException(404, "Venue image not found")
    return Response(content=image.data, media_type="image/webp", headers={"Cache-Control": "private, no-store"})
