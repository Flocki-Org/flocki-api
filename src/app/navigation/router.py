"""Account-owned menu ordering. This cannot change links or grant access."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from src.app.database import get_db
from src.app.navigation.models import NavigationPreference
from src.app.users.models.login import TokenData
from src.app.users.routers.login import get_current_user

router = APIRouter(tags=["Navigation"])
MenuKey = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=80,
                                          pattern=r"^[a-z0-9][a-z0-9-]*$")]


class SectionOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    key: MenuKey
    links: list[MenuKey] = Field(default_factory=list, max_length=500)
    pinned: bool | None = None

    @model_validator(mode="after")
    def unique_links(self):
        if self.pinned is not None and not (self.key == "worship" or self.key.startswith("ministry-") and self.key[9:].isdigit()):
            raise ValueError("Only ministries can be pinned")
        if len(self.links) != len(set(self.links)):
            raise ValueError("Links cannot be repeated within a section")
        return self


class MenuOrder(BaseModel):
    model_config = ConfigDict(extra="forbid")
    sections: list[SectionOrder] = Field(default_factory=list, max_length=500)

    @model_validator(mode="after")
    def unique_sections(self):
        keys = [section.key for section in self.sections]
        if len(keys) != len(set(keys)):
            raise ValueError("Sections cannot be repeated")
        return self


def account_id(response: Response, actor: TokenData = Depends(get_current_user)) -> int:
    response.headers["Cache-Control"] = "private, no-store"
    if actor.user_id is None:
        raise HTTPException(403, "A signed-in account is required to arrange the menu")
    return actor.user_id


@router.get("/navigation/menu-order", response_model=MenuOrder, response_model_exclude_none=True)
def get_menu_order(user_id: int = Depends(account_id), db: Session = Depends(get_db)):
    saved = db.get(NavigationPreference, user_id)
    return MenuOrder(sections=saved.sections if saved else [])


@router.put("/navigation/menu-order", response_model=MenuOrder, response_model_exclude_none=True)
def save_menu_order(payload: MenuOrder, user_id: int = Depends(account_id), db: Session = Depends(get_db)):
    sections = [section.model_dump(exclude_none=True) for section in payload.sections]
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    statement = insert(NavigationPreference).values(user_id=user_id, sections=sections)
    db.execute(statement.on_conflict_do_update(index_elements=[NavigationPreference.user_id],
                                               set_={"sections": statement.excluded.sections}))
    db.commit()
    return payload


@router.delete("/navigation/menu-order", response_model=MenuOrder, response_model_exclude_none=True)
def reset_menu_order(user_id: int = Depends(account_id), db: Session = Depends(get_db)):
    db.execute(delete(NavigationPreference).where(NavigationPreference.user_id == user_id))
    db.commit()
    return MenuOrder()
