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
        log.warning("Trello request failed (%s %s)", path, response.status_code)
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
