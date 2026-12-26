"""Trello REST helpers. Access tokens stay in this module and oauth.py."""
from __future__ import annotations

import logging

import requests
from fastapi import HTTPException

log = logging.getLogger(__name__)
API = "https://api.trello.com/1"


def _get(access_token: str, path: str, **params):
    try:
        response = requests.get(
            API + path,
            params=params,
            headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
            timeout=8,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise HTTPException(503, "Trello unavailable") from None
    if response.status_code in {401, 403}:
        raise HTTPException(409, "Reauthorise Trello")
    if response.status_code == 404:
        raise HTTPException(404, "Trello board is unavailable")
    if response.status_code >= 400:
        from src.app.domain_events.outbox import count
        count("trello_rate_limits" if response.status_code == 429 else "trello_provider_errors")
        log.warning("Trello request failed path=%s status=%s", path.split("?")[0], response.status_code)
        raise HTTPException(503, "Trello unavailable")
    try:
        return response.json()
    except ValueError:
        raise HTTPException(503, "Trello unavailable") from None


def list_member_boards(access_token: str) -> list[dict]:
    data = _get(
        access_token,
        "/members/me/boards",
        filter="open",
        fields="id,name,closed,idOrganization,url,shortUrl",
        lists="none",
        organization="true",
        organization_fields="id,name",
    )
    if not isinstance(data, list):
        raise HTTPException(503, "Trello unavailable")
    return data


def get_board(access_token: str, board_id: str) -> dict:
    data = _get(
        access_token,
        f"/boards/{board_id}",
        fields="id,name,closed,idOrganization,url,shortUrl",
    )
    if not isinstance(data, dict) or not data.get("id"):
        raise HTTPException(404, "Trello board is unavailable")
    return data


def list_board_lists(access_token: str, board_id: str) -> list[dict]:
    data = _get(access_token, f"/boards/{board_id}/lists", filter="all")
    if not isinstance(data, list):
        raise HTTPException(503, "Trello unavailable")
    return data


def _send(access_token: str, method: str, path: str, payload: dict | None = None):
    try:
        response = requests.request(
            method,
            API + path,
            json=payload,
            headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
            timeout=8,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise HTTPException(503, "Trello unavailable") from None
    if response.status_code in {401, 403}:
        raise HTTPException(409, "Reauthorise Trello")
    if response.status_code >= 400:
        log.warning("Trello request failed (%s %s)", path, response.status_code)
        raise HTTPException(503, "Trello unavailable")
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        raise HTTPException(503, "Trello unavailable") from None


def create_webhook(access_token: str, *, callback_url: str, board_id: str, description: str) -> dict:
    data = _send(access_token, "POST", "/webhooks", {
        "callbackURL": callback_url,
        "idModel": board_id,
        "description": description,
    })
    if not isinstance(data, dict) or not data.get("id"):
        raise HTTPException(503, "Trello webhook could not be registered")
    return data


def delete_webhook(access_token: str, webhook_id: str) -> None:
    _send(access_token, "DELETE", f"/webhooks/{webhook_id}")


class UncertainTrelloResult(Exception):
    """The provider outcome is unknown. Callers must not retry a create."""


def get_card(access_token: str, card_id: str) -> dict | None:
    try:
        response = requests.get(
            API + f"/cards/{card_id}",
            params={"fields": "id,name,desc,due,dueComplete,idList,idBoard,closed,pos,idMembers,dateLastActivity"},
            headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
            timeout=8,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise HTTPException(503, "Trello unavailable") from None
    if response.status_code == 404:
        return None
    if response.status_code in {401, 403}:
        raise HTTPException(409, "Reauthorise Trello")
    if response.status_code == 429:
        raise HTTPException(429, "Trello rate limited")
    if response.status_code >= 400:
        log.warning("Trello request failed (%s %s)", f"/cards/{card_id}", response.status_code)
        raise HTTPException(503, "Trello unavailable")
    try:
        data = response.json()
    except ValueError:
        raise HTTPException(503, "Trello unavailable") from None
    if not isinstance(data, dict) or not data.get("id"):
        return None
    return data


def list_list_cards(access_token: str, list_id: str) -> list[dict]:
    data = _get(access_token, f"/lists/{list_id}/cards", fields="id,pos,idList,closed")
    if not isinstance(data, list):
        raise HTTPException(503, "Trello unavailable")
    return data


CARD_FIELDS = "id,name,desc,due,dueComplete,idList,idBoard,closed,pos,idMembers,dateLastActivity"


def list_board_cards(access_token: str, board_id: str) -> list[dict]:
    """Return every card, including archived. A failed page raises; callers must not treat that as deletion."""
    cards = []
    before = None
    seen = set()
    for _ in range(50):
        params = {"fields": CARD_FIELDS, "filter": "all", "limit": 100}
        if before:
            params["before"] = before
        page = _get(access_token, f"/boards/{board_id}/cards", **params)
        if not isinstance(page, list):
            raise HTTPException(503, "Trello unavailable")
        fresh = [item for item in page if item.get("id") and item["id"] not in seen]
        if not fresh:
            return cards
        for item in fresh:
            seen.add(item["id"])
            cards.append(item)
        if len(page) < 100:
            return cards
        before = page[-1].get("id")
        if not before:
            raise HTTPException(503, "Trello unavailable")
    raise HTTPException(503, "Trello card list is incomplete")


def create_card(access_token: str, *, list_id: str, name: str, desc: str = "", due: str | None = None,
                due_complete: bool = False, pos: float | str | None = None) -> dict:
    payload = {"idList": list_id, "name": name, "desc": desc or "", "dueComplete": bool(due_complete)}
    if due:
        payload["due"] = due
    if pos is not None:
        payload["pos"] = pos
    try:
        response = requests.post(
            API + "/cards",
            json=payload,
            headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
            timeout=8,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise UncertainTrelloResult("Trello create outcome is unknown") from None
    if response.status_code >= 500 or response.status_code == 429:
        raise UncertainTrelloResult("Trello create outcome is unknown")
    if response.status_code in {401, 403}:
        raise HTTPException(409, "Reauthorise Trello")
    if response.status_code >= 400:
        log.warning("Trello create failed (%s)", response.status_code)
        raise HTTPException(503, "Trello unavailable")
    try:
        data = response.json()
    except ValueError:
        raise UncertainTrelloResult("Trello create outcome is unknown") from None
    if not isinstance(data, dict) or not data.get("id"):
        raise UncertainTrelloResult("Trello create outcome is unknown")
    return data


def list_board_members(access_token: str, board_id: str) -> list[dict]:
    data = _get(access_token, f"/boards/{board_id}/members", fields="id,username,fullName")
    if not isinstance(data, list):
        raise HTTPException(503, "Trello unavailable")
    return data


def list_card_comments(access_token: str, card_id: str) -> list[dict]:
    data = _get(
        access_token,
        f"/cards/{card_id}/actions",
        filter="commentCard",
        fields="id,data,date,idMemberCreator,memberCreator",
    )
    if not isinstance(data, list):
        raise HTTPException(503, "Trello unavailable")
    return data


def add_card_member(access_token: str, card_id: str, member_id: str) -> None:
    _send(access_token, "POST", f"/cards/{card_id}/idMembers", {"value": member_id})


def remove_card_member(access_token: str, card_id: str, member_id: str) -> None:
    _send(access_token, "DELETE", f"/cards/{card_id}/idMembers/{member_id}")


def add_card_comment(access_token: str, card_id: str, text: str) -> dict:
    try:
        response = requests.post(
            API + f"/cards/{card_id}/actions/comments",
            json={"text": text},
            headers={"Authorization": "Bearer " + access_token, "Accept": "application/json"},
            timeout=8,
            allow_redirects=False,
        )
    except requests.RequestException:
        raise UncertainTrelloResult("Trello comment create outcome is unknown") from None
    if response.status_code >= 500 or response.status_code == 429:
        raise UncertainTrelloResult("Trello comment create outcome is unknown")
    if response.status_code in {401, 403}:
        raise HTTPException(409, "Reauthorise Trello")
    if response.status_code >= 400:
        log.warning("Trello comment create failed (%s)", response.status_code)
        raise HTTPException(503, "Trello unavailable")
    try:
        data = response.json()
    except ValueError:
        raise UncertainTrelloResult("Trello comment create outcome is unknown") from None
    if not isinstance(data, dict) or not data.get("id"):
        raise UncertainTrelloResult("Trello comment create outcome is unknown")
    return data


def public_member(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "username": row.get("username"),
        "full_name": row.get("fullName") or row.get("full_name"),
    }


def update_card(access_token: str, card_id: str, **fields) -> dict:
    payload = {key: value for key, value in fields.items() if value is not None or key in {"due", "desc", "name"}}
    if "dueComplete" in fields:
        payload["dueComplete"] = bool(fields["dueComplete"])
    data = _send(access_token, "PUT", f"/cards/{card_id}", payload)
    if not isinstance(data, dict):
        raise HTTPException(503, "Trello unavailable")
    return data


def public_board(row: dict) -> dict:
    organization = row.get("organization") if isinstance(row.get("organization"), dict) else {}
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "closed": bool(row.get("closed")),
        "organization_id": row.get("idOrganization") or organization.get("id"),
        "organization_name": organization.get("name"),
        "url": row.get("url") or row.get("shortUrl"),
    }


def public_list(row: dict) -> dict:
    return {
        "id": row.get("id"),
        "name": row.get("name"),
        "closed": bool(row.get("closed")),
        "position": row.get("pos"),
    }
