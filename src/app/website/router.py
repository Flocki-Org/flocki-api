"""Admin routes are protected by the application's access policy."""

from datetime import UTC, datetime
from io import BytesIO
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request, Response, UploadFile
from PIL import Image, ImageOps
from sqlalchemy import select
from starlette.datastructures import Headers

from src.app.church.models.database.models import Church
from src.app.database import get_db
from src.app.media.services.mediaService import MediaService, NoMediaItemException
from src.app.tenancy.context import require_tenant

from .models import Publication, Website, WebsiteImage
from .schemas import Site, initial_site
from .service import (
    calendar,
    editor_document,
    image_ids,
    live_document,
    public_data,
    public_events,
    regular_services,
    sources,
    validate_references,
    visible,
)


def no_cache(response: Response):
    response.headers["Cache-Control"] = "no-store"


router = APIRouter(tags=["Website editor"], dependencies=[Depends(no_cache)])
public_router = APIRouter(prefix="/website-api", tags=["Public website"], dependencies=[Depends(no_cache)])


def church_record(db, lock=False):
    query = select(Church).order_by(Church.id).limit(1)
    church = db.scalar(query.with_for_update() if lock else query)
    if not church:
        raise HTTPException(404, "Set up the church first")
    return church


def check_version(db, revision):
    # Lock the existing church row even on the first draft creation.
    church_record(db, True)
    site = db.scalar(select(Website).order_by(Website.id).limit(1))
    if (site.revision if site else 0) != revision:
        raise HTTPException(409, "This website changed elsewhere. Reload before continuing.")
    return site


@router.get("/website")
def editor(request: Request, db=Depends(get_db)):
    church = church_record(db)
    site = db.scalar(select(Website).order_by(Website.id).limit(1))
    live = live_document(db)
    choices = sources(db, request.state.access_actor)
    draft = editor_document(site.draft) if site else initial_site(church)
    if not site and church.logo_image_id and db.get(WebsiteImage, church.logo_image_id):
        draft["logo"] = church.logo_image_id
        draft["lockup"] = True
    options = {e["source"]: e for e in choices["events"]}
    for listing in draft["listings"]:
        options.setdefault(listing["source"], listing)
    schedule = calendar(db, [{"source": key} for key in options])
    return dict(
        draft=draft,
        revision=site.revision if site else 0,
        mode=live["mode"] if live else "disabled",
        external=live and live["external"],
        schedule=schedule,
        regular_services=regular_services(db, list(options)),
        public_events=public_events(db, 12, preview=True),
        **choices,
        images=[
            {"id": i.id, "name": i.name}
            for i in db.scalars(select(WebsiteImage).order_by(WebsiteImage.id.desc()))
        ],
        history=[
            {"version": i, "created": d}
            for i, d in db.execute(
                select(Publication.id, Publication.created).order_by(Publication.id.desc()).limit(20)
            )
        ],
    )


@router.get("/website/history/{version}")
def history(version: int, db=Depends(get_db)):
    item = db.get(Publication, version)
    if not item:
        raise HTTPException(404)
    return editor_document(item.content)


@router.put("/website")
def save(payload: Site, revision: int, request: Request, db=Depends(get_db)):
    site = check_version(db, revision)
    draft = payload.model_dump(mode="json")
    validate_references(db, request.state.access_actor, draft, site.draft if site else {})
    if not site:
        site = Website()
        db.add(site)
    site.draft = draft
    site.revision = revision + 1
    db.commit()
    return {"revision": revision + 1}


@router.post("/website/publish")
def publish(revision: int, db=Depends(get_db)):
    site = check_version(db, revision)
    if not site or site.draft["mode"] == "disabled":
        raise HTTPException(422, "Select a website type first")
    draft = site.draft
    if draft["mode"] == "external" and not draft["external"]:
        raise HTTPException(422, "Enter the external website address")
    if draft["mode"] == "hosted" and not draft["name"]:
        raise HTTPException(422, "Enter the church name")
    publication = Publication(content=draft, created=datetime.now(UTC).replace(tzinfo=None))
    db.add(publication)
    db.flush()
    site.live = publication.id
    site.revision += 1
    db.commit()
    return {"revision": revision + 1}


@router.post("/website/unpublish")
def unpublish(revision: int, db=Depends(get_db)):
    site = check_version(db, revision)
    if site:
        site.live = None
        site.revision += 1
        db.commit()
    return {"revision": revision + int(site is not None)}


@router.post("/website/images")
def upload(file: UploadFile, media: MediaService = Depends(MediaService), db=Depends(get_db)):
    data = file.file.read(6 * 1024 * 1024 + 1)
    if len(data) > 6 * 1024 * 1024:
        raise HTTPException(413, "Images must be under 6 MB")
    output = BytesIO()
    try:
        with Image.open(BytesIO(data), formats=["JPEG", "PNG", "WEBP"]) as image:
            if image.width * image.height > 24000000:
                raise ValueError()
            image.thumbnail((1920, 1920))
            normal = ImageOps.exif_transpose(image).convert("RGBA")
            normal.info.clear()
            normal.save(output, "WEBP", quality=85)
    except (ValueError, OSError, Image.DecompressionBombError) as error:
        raise HTTPException(422, "Choose a JPEG, PNG or WebP up to 24 megapixels") from error
    safe = UploadFile(output, headers=Headers({"content-type": "image/webp"}))
    item = media.upload_media_item(safe, uuid4().hex + ".webp")
    name = (file.filename or "Website image")[:150]
    db.add(WebsiteImage(id=item.id, name=name))
    db.commit()
    return {"id": item.id, "name": name}


def serve_image(image_id, media, db):
    if not db.get(WebsiteImage, image_id):
        raise HTTPException(404)
    try:
        response = media.get_media_item_by_id(image_id, as_attachment=False)
    except NoMediaItemException as exc:
        raise HTTPException(404) from exc
    response.headers.update({"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})
    return response


@router.get("/website/images/{image_id}")
def preview_image(image_id: int, media: MediaService = Depends(MediaService), db=Depends(get_db)):
    return serve_image(image_id, media, db)


def hosted(db=Depends(get_db)):
    doc = live_document(db)
    if not doc or doc["mode"] != "hosted":
        raise HTTPException(404, "Website unavailable", headers={"Cache-Control": "no-store"})
    return doc


@public_router.get("/website/images/{image_id}")
def public_image(
    image_id: int, doc=Depends(hosted), media: MediaService = Depends(MediaService), db=Depends(get_db)
):
    site = visible(doc)
    site["listings"] = []
    if image_id not in image_ids(site):
        raise HTTPException(404)
    return serve_image(image_id, media, db)


@public_router.get("/website")
def website(doc=Depends(hosted), db=Depends(get_db)):
    from src.app.i18n import church_locale
    return {**public_data(db, doc), "default_locale": church_locale(db), "is_demo": require_tenant().is_demo}


@public_router.get("/events")
def events(data=Depends(website)):
    return data["events"]


@public_router.get("/sermons")
def sermons(data=Depends(website)):
    return data["sermons"]


@public_router.get("/services")
def services(data=Depends(website)):
    return data["services"]
