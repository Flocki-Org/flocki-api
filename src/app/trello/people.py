"""Confirmed Flocki person to Trello member mappings. Suggestions are never applied automatically."""
from __future__ import annotations

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.ministry_tasks.service import board_people
from src.app.trello import client
from src.app.trello.mapping import _mapping, _require_live_connection
from src.app.trello.models import TrelloMemberMapping
from src.app.trello.service import _reject_demo, access_token_for


def _rows(db: Session, mapping_id):
    return list(db.scalars(select(TrelloMemberMapping).where(
        TrelloMemberMapping.board_mapping_id == mapping_id,
    ).order_by(TrelloMemberMapping.id)))


def person_for_member(db: Session, mapping_id, member_id: str | None):
    if not member_id:
        return None
    row = db.scalar(select(TrelloMemberMapping).where(
        TrelloMemberMapping.board_mapping_id == mapping_id,
        TrelloMemberMapping.trello_member_id == member_id,
    ))
    return row.person_id if row is not None else None


def member_for_person(db: Session, mapping_id, person_id: int | None):
    if not person_id:
        return None
    row = db.scalar(select(TrelloMemberMapping).where(
        TrelloMemberMapping.board_mapping_id == mapping_id,
        TrelloMemberMapping.person_id == person_id,
    ))
    return row.trello_member_id if row is not None else None


def mapped_member_ids(db: Session, mapping_id) -> set[str]:
    return {row.trello_member_id for row in _rows(db, mapping_id)}


def mapped_person_ids(db: Session, mapping_id) -> set[int]:
    return {row.person_id for row in _rows(db, mapping_id)}


def member_workspace(db: Session, mapping_id) -> dict:
    _reject_demo()
    row = _mapping(db, mapping_id)
    _require_live_connection(db, row.connection_id)
    token = access_token_for(db, row.connection_id)
    members = [client.public_member(item) for item in client.list_board_members(token, row.trello_board_id) if item.get("id")]
    people = board_people(db, row.ministry_id)
    mappings = [
        {"person_id": item.person_id, "trello_member_id": item.trello_member_id}
        for item in _rows(db, row.id)
    ]
    mapped_people = {item["person_id"] for item in mappings}
    mapped_members = {item["trello_member_id"] for item in mappings}
    # Names and emails are not used. Administrators confirm every mapping.
    return {
        "mapping_id": str(row.id),
        "people": people,
        "members": members,
        "mappings": mappings,
        "suggestions": [],
        "unmapped_people": [person for person in people if person["id"] not in mapped_people],
        "unmapped_members": [member for member in members if member["id"] not in mapped_members],
    }


def save_member_mappings(db: Session, actor, mapping_id, payload: dict) -> dict:
    _reject_demo()
    row = _mapping(db, mapping_id, lock=True)
    _require_live_connection(db, row.connection_id)
    token = access_token_for(db, row.connection_id)
    members = {str(item.get("id")) for item in client.list_board_members(token, row.trello_board_id) if item.get("id")}
    people = {person["id"] for person in board_people(db, row.ministry_id)}
    items = payload.get("mappings")
    if not isinstance(items, list):
        raise HTTPException(422, "Provide confirmed member mappings")
    cleaned = []
    seen_people = set()
    seen_members = set()
    for raw in items:
        try:
            person_id = int(raw.get("person_id"))
        except (TypeError, ValueError):
            raise HTTPException(422, "Map a Flocki person to a Trello member") from None
        member_id = str(raw.get("trello_member_id") or "").strip()
        if person_id not in people:
            raise HTTPException(422, "Choose a person who belongs to this ministry")
        if member_id not in members:
            raise HTTPException(422, "Choose a member of the mapped Trello board")
        if person_id in seen_people or member_id in seen_members:
            raise HTTPException(422, "Each person and Trello member can be mapped once")
        seen_people.add(person_id)
        seen_members.add(member_id)
        cleaned.append((person_id, member_id))
    for existing in _rows(db, row.id):
        db.delete(existing)
    db.flush()
    for person_id, member_id in cleaned:
        db.add(TrelloMemberMapping(
            board_mapping_id=row.id,
            person_id=person_id,
            trello_member_id=member_id,
            confirmed_by=getattr(actor, "id", None),
        ))
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(422, "Member mapping is invalid") from None
    return member_workspace(db, row.id)
