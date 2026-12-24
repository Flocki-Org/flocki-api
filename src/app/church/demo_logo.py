"""Install the approved demo logo once, without changing other churches or later replacements."""

from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.church.models.database.models import Church
from src.app.config import settings
from src.app.media.models.database.models import MediaItem
from src.app.utils.s3Utils import S3Utils
from src.app.website.models import WebsiteImage

DEMO_CREATED = datetime(2026, 11, 5, 7, 7, 0, 209550)
LOGO_KEY = "citychurch-a31de9dec8a14d808932559fe8599fe7.webp"


def install_demo_logo(db: Session):
    if settings.flocki_media_store != "s3":
        return
    church = db.scalar(
        select(Church)
        .where(
            Church.name == "CityChurch",
            Church.created == DEMO_CREATED,
            Church.name == "CityChurch",
            Church.logo_image_id.is_(None),
        )
        .with_for_update()
    )
    if not church or db.scalar(select(MediaItem.id).where(MediaItem.filename == LOGO_KEY)):
        return

    storage = S3Utils(
        bucket_name=settings.flocki_s3_bucket_name,
        region=settings.flocki_s3_region_name,
        access_key=settings.flocki_s3_access_key,
        secret_access_key=settings.flocki_s3_secret_access_key,
    )
    with Path(__file__).with_name("citychurch.webp").open("rb") as image:
        if not storage.upload_file(image, LOGO_KEY):
            raise RuntimeError("Demo logo upload failed")
    item = MediaItem(
        store="s3",
        created=datetime.now(UTC).replace(tzinfo=None),
        filename=LOGO_KEY,
        content_type="image/webp",
        address=f"s3://{settings.flocki_s3_bucket_name}/{LOGO_KEY}",
        description="CityChurch logo",
    )
    db.add(item)
    db.flush()
    db.add(WebsiteImage(id=item.id, name="CityChurch.webp"))
    church.logo_image_id = item.id
