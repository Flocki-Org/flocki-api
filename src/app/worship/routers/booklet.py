import datetime
from typing import Annotated
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, Field

from src.app.events.routers.event import _handle
from src.app.events.permissions import require_plan
from src.app.events.services.eventService import EventService
from src.app.users.models.user import User
from src.app.users.routers.login import get_current_user
from src.app.worship.models.songs import SheetType
from src.app.worship.services.bookletService import BookletService, BookletSong, MAX_SONGS

router = APIRouter(tags=["Song booklets"])


class CustomBooklet(BaseModel):
    title: str = Field(default="Custom song booklet", min_length=1, max_length=120)
    song_ids: list[Annotated[int, Field(gt=0)]] = Field(min_length=1, max_length=MAX_SONGS)
    type: SheetType
    allow_partial: bool = False


def _download(pdf, title):
    safe_name = "".join(c if c.isalnum() or c in " ._-" else "-" for c in title[:150])
    return Response(pdf, media_type="application/pdf", headers={
        "Content-Disposition": "attachment; filename*=UTF-8''" + quote(safe_name + ".pdf", safe=""),
        "Cache-Control": "private, no-store",
        "X-Content-Type-Options": "nosniff",
    })


@router.post("/song-booklets", response_class=Response)
def custom_booklet(payload: CustomBooklet, current_user: User = Depends(get_current_user),
                   booklets: BookletService = Depends(BookletService)):
    title = f"{payload.title.strip() or 'Custom song booklet'} - {payload.type.value.title()}"
    entries = [BookletSong(song_id, "") for song_id in payload.song_ids]
    return _download(booklets.render(entries, payload.type, title, payload.allow_partial, hide_unknown=True), title)


@router.get("/events/occurrences/{series_id}/{original_date}/booklets/{kind}", response_class=Response)
def service_booklet(series_id: int, original_date: datetime.date, kind: SheetType, allow_partial: bool = False,
                    current_user: User = Depends(get_current_user), events: EventService = Depends(EventService),
                    booklets: BookletService = Depends(BookletService)):
    plan = _handle(events.get_plan, series_id, original_date)
    require_plan(events.dao.db, current_user, plan)
    require_plan(events.dao.db, current_user, plan, "service_booklets.view")
    if plan.occurrence.status == "cancelled":
        raise HTTPException(409, "This service was cancelled.")
    entries = [BookletSong(item.song_id, item.title, item.song_key)
               for item in plan.items if item.item_type == "song"]
    title = f"{plan.occurrence.title} {plan.occurrence.date} - {kind.value.title()}"
    return _download(booklets.render(entries, kind, title, allow_partial), title)
