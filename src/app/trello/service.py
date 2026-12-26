"""Trello connection lifecycle: authorise, refresh, reauthorise, revoke, disconnect."""
from __future__ import annotations

import logging
import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from src.app.trello import oauth
from src.app.trello.crypto import (
    CURRENT_KEY_VERSION,
    decrypt_secret,
    encrypt_secret,
    encryption_key,
    hash_state,
)
from src.app.trello.models import TrelloConnection, TrelloOAuthState
from src.app.tenancy.context import current_tenant, require_tenant

log = logging.getLogger(__name__)

CONNECTION_STATES = frozenset({
    "pending",
    "connected",
    "degraded",
    "reauthorisation_required",
    "paused",
    "disconnected",
})
ACTIVE_TOKEN_STATES = frozenset({"connected", "degraded", "paused"})


def _now():
    return datetime.now(UTC).replace(tzinfo=None)


def _reject_demo():
    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise HTTPException(409, "External integrations are disabled in demo workspaces")


def public_connection(row: TrelloConnection | None, *, manage: bool) -> dict:
    if row is None:
        return dict(
            id=None, status="disconnected", manage=manage, member_id=None, username=None,
            display_name=None, scopes=[], access_expires_at=None, refresh_expires_at=None,
            last_error=None, paused=False,
        )
    scopes = [part for part in (row.scopes or "").split() if part]
    return dict(
        id=str(row.id),
        status=row.status,
        manage=manage,
        member_id=row.trello_member_id,
        username=row.trello_username,
        display_name=row.trello_display_name,
        scopes=scopes,
        access_expires_at=row.access_expires_at.isoformat() if row.access_expires_at else None,
        refresh_expires_at=row.refresh_expires_at.isoformat() if row.refresh_expires_at else None,
        last_error=row.last_error,
        paused=row.status == "paused",
        created_at=row.created_at.isoformat() if row.created_at else None,
        updated_at=row.updated_at.isoformat() if row.updated_at else None,
    )


def list_status(db: Session, *, manage: bool) -> dict:
    rows = list(db.scalars(select(TrelloConnection).order_by(TrelloConnection.created_at.desc())))
    connections = [public_connection(row, manage=manage) for row in rows if manage or row.status != "disconnected"]
    if not manage:
        connections = [
            {key: value for key, value in item.items() if key not in {"last_error"}}
            for item in connections
        ]
    configured = any(item["status"] not in {None, "disconnected", "pending"} for item in connections)
    return dict(configured=configured, manage=manage, connections=connections)


def _connection(db: Session, connection_id, *, lock=False) -> TrelloConnection:
    try:
        ident = connection_id if isinstance(connection_id, UUID) else UUID(str(connection_id))
    except (TypeError, ValueError):
        raise HTTPException(404, "Connection unavailable") from None
    query = select(TrelloConnection).where(TrelloConnection.id == ident)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    row = db.scalar(query)
    if row is None:
        raise HTTPException(404, "Connection unavailable")
    return row


def _clear_tokens(row: TrelloConnection) -> None:
    row.access_token_encrypted = None
    row.refresh_token_encrypted = None
    row.access_expires_at = None
    row.refresh_expires_at = None


def _store_tokens(row: TrelloConnection, payload: dict, scopes: list[str]) -> None:
    now = _now()
    expires_in = int(payload.get("expires_in") or 3600)
    row.access_token_encrypted = encrypt_secret(payload["access_token"])
    row.refresh_token_encrypted = encrypt_secret(payload["refresh_token"])
    row.key_version = CURRENT_KEY_VERSION
    row.access_expires_at = now + timedelta(seconds=max(expires_in, 1))
    row.refresh_expires_at = now + timedelta(seconds=oauth.REFRESH_TTL_SECONDS)
    row.scopes = " ".join(scopes)
    row.last_refreshed_at = now
    row.last_error = None
    row.updated_at = now


def start_authorisation(db: Session, actor, *, connection_id=None) -> dict:
    _reject_demo()
    require_tenant()
    oauth._setting("CLIENT_ID")
    oauth._setting("CLIENT_SECRET")
    encryption_key()
    now = _now()
    connection = None
    if connection_id is not None:
        connection = _connection(db, connection_id, lock=True)
        if connection.status == "disconnected":
            raise HTTPException(409, "Reconnect Trello with a new authorisation")
        connection.updated_at = now
    else:
        connection = TrelloConnection(status="pending", created_by=getattr(actor, "id", None), key_version=CURRENT_KEY_VERSION)
        db.add(connection)
        db.flush()
    state = secrets.token_urlsafe(32)
    verifier, challenge = oauth.new_pkce()
    redirect = oauth.redirect_uri()
    db.add(TrelloOAuthState(
        state_hash=hash_state(state),
        initiated_by=int(actor.id),
        connection_id=connection.id,
        code_verifier_encrypted=encrypt_secret(verifier),
        key_version=CURRENT_KEY_VERSION,
        redirect_uri=redirect,
        expires_at=now + timedelta(seconds=oauth.STATE_TTL_SECONDS),
    ))
    db.commit()
    url = oauth.authorization_url(state=state, challenge=challenge, redirect=redirect)
    dumped = url + str(connection.id)
    if verifier in dumped or state not in url:
        raise HTTPException(500, "Trello authorisation could not be started")
    return dict(
        url=url,
        connection_id=str(connection.id),
        expires_in=oauth.STATE_TTL_SECONDS,
        status=connection.status,
    )


def _consume_state(db: Session, state: str) -> TrelloOAuthState:
    if not state:
        raise HTTPException(422, "Restart connection")
    row = db.scalar(select(TrelloOAuthState).where(TrelloOAuthState.state_hash == hash_state(state)).with_for_update())
    now = _now()
    if row is None or row.consumed_at is not None or row.expires_at <= now:
        raise HTTPException(422, "Restart connection")
    row.consumed_at = now
    db.flush()
    return row


def complete_callback(db: Session, *, code: str | None, state: str | None, error: str | None = None) -> dict:
    _reject_demo()
    tenant = require_tenant()
    pending = _consume_state(db, state or "")
    if pending.initiated_by is None:
        raise HTTPException(422, "Restart connection")
    connection = _connection(db, pending.connection_id, lock=True) if pending.connection_id else None
    if connection is None:
        db.commit()
        raise HTTPException(422, "Restart connection")
    if error:
        connection.last_error = "Trello authorisation was denied"
        if connection.status == "pending" and not connection.access_token_encrypted:
            connection.status = "disconnected"
            connection.disconnected_at = _now()
            _clear_tokens(connection)
        db.commit()
        raise HTTPException(422, "Trello authorisation was denied")
    if not code:
        db.commit()
        raise HTTPException(422, "Restart connection")
    verifier = decrypt_secret(pending.code_verifier_encrypted, pending.key_version)
    redirect = pending.redirect_uri
    connection_id = connection.id
    initiated_by = pending.initiated_by
    connection_version = connection.updated_at
    db.commit()
    try:
        payload = oauth.exchange_code(code=code, verifier=verifier, redirect=redirect)
        scopes = oauth.require_scopes(payload)
        member = oauth.fetch_member(payload["access_token"])
    except HTTPException:
        connection = _connection(db, connection_id, lock=True)
        connection.last_error = "Trello authorisation failed"
        if not connection.access_token_encrypted:
            connection.status = "pending"
        db.commit()
        raise
    connection = _connection(db, connection_id, lock=True)
    if connection.status == "disconnected" or connection.updated_at != connection_version:
        raise HTTPException(409, "Trello connection changed; restart authorisation")
    member_id = str(member["id"])
    taken = db.scalar(select(TrelloConnection).where(
        TrelloConnection.trello_member_id == member_id,
        TrelloConnection.status != "disconnected",
        TrelloConnection.id != connection.id,
    ))
    if taken is not None:
        connection.last_error = "This Trello account is already connected"
        db.commit()
        raise HTTPException(409, "This Trello account is already connected")
    previous_status = connection.status
    _store_tokens(connection, payload, scopes)
    connection.trello_member_id = member_id
    connection.trello_username = (member.get("username") or "")[:128] or None
    connection.trello_display_name = (member.get("fullName") or "")[:128] or None
    connection.status = "paused" if previous_status == "paused" else "connected"
    connection.disconnected_at = None
    connection.created_by = connection.created_by or initiated_by
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "This Trello account is already connected") from None
    result = public_connection(connection, manage=True)
    dumped = str(result)
    if payload["access_token"] in dumped or payload["refresh_token"] in dumped:
        raise HTTPException(500, "Trello authorisation could not be completed")
    log.info("Trello connection %s authorised for tenant %s", connection.id, tenant.slug)
    return result


def refresh_connection(db: Session, connection_id, *, force=False) -> dict:
    _reject_demo()
    connection = _connection(db, connection_id, lock=True)
    if connection.status in {"disconnected", "pending"} or not connection.refresh_token_encrypted:
        raise HTTPException(409, "Connect Trello first")
    if connection.status == "reauthorisation_required":
        raise HTTPException(409, "Reauthorise Trello")
    now = _now()
    if connection.refresh_expires_at and connection.refresh_expires_at <= now:
        connection.status = "reauthorisation_required"
        connection.last_error = "Trello refresh token expired"
        _clear_tokens(connection)
        db.commit()
        raise HTTPException(409, "Reauthorise Trello")
    if (
        not force
        and connection.access_expires_at
        and connection.access_expires_at > now + timedelta(seconds=oauth.REFRESH_SKEW_SECONDS)
        and connection.access_token_encrypted
    ):
        db.commit()
        return public_connection(connection, manage=True)
    refresh_token = decrypt_secret(connection.refresh_token_encrypted, connection.key_version)
    previous_status = connection.status
    # Hold this row lock across the bounded token refresh HTTP call. A competing
    # refresh/disconnect must wait and then re-read the current credentials.
    try:
        payload = oauth.refresh_tokens(refresh_token)
        scopes = oauth.require_scopes(payload)
    except HTTPException as exc:
        connection = _connection(db, connection_id, lock=True)
        if exc.status_code == 422:
            connection.status = "reauthorisation_required"
            connection.last_error = "Trello authorisation was revoked or expired"
            _clear_tokens(connection)
        else:
            if previous_status != "paused":
                connection.status = "degraded"
            connection.last_error = "Trello refresh failed"
        from src.app.domain_events.outbox import count
        count("trello_refresh_failures")
        db.commit()
        if exc.status_code == 422:
            raise HTTPException(409, "Reauthorise Trello") from None
        raise
    connection = _connection(db, connection_id, lock=True)
    _store_tokens(connection, payload, scopes)
    connection.status = "paused" if previous_status == "paused" else "connected"
    db.commit()
    result = public_connection(connection, manage=True)
    dumped = str(result)
    if payload.get("access_token") in dumped or payload.get("refresh_token") in dumped:
        raise HTTPException(500, "Trello refresh could not be completed")
    return result


def access_token_for(db: Session, connection_id) -> str:
    """Return a usable access token to trusted server-side callers. Never send this to HTTP clients."""
    refresh_connection(db, connection_id)
    connection = _connection(db, connection_id)
    if connection.status not in ACTIVE_TOKEN_STATES or not connection.access_token_encrypted:
        raise HTTPException(409, "Connect Trello first")
    return decrypt_secret(connection.access_token_encrypted, connection.key_version)


def reauthorise(db: Session, actor, connection_id) -> dict:
    _reject_demo()
    connection = _connection(db, connection_id)
    if connection.status == "disconnected":
        raise HTTPException(409, "Reconnect Trello with a new authorisation")
    return start_authorisation(db, actor, connection_id=connection.id)


def revoke_connection(db: Session, actor, connection_id) -> dict:
    """Drop stored tokens after a local or provider revocation. The Trello grant itself is removed in the Atlassian account."""
    _reject_demo()
    connection = _connection(db, connection_id, lock=True)
    if connection.status == "disconnected":
        raise HTTPException(409, "Connect Trello first")
    _clear_tokens(connection)
    connection.status = "reauthorisation_required"
    connection.last_error = "Trello access was revoked"
    connection.updated_at = _now()
    db.commit()
    log.info("Trello connection %s revoked by %s", connection.id, getattr(actor, "id", None))
    return public_connection(connection, manage=True)


def disconnect_connection(db: Session, actor, connection_id) -> dict:
    _reject_demo()
    connection = _connection(db, connection_id, lock=True)
    _clear_tokens(connection)
    connection.status = "disconnected"
    connection.paused_at = None
    connection.disconnected_at = _now()
    connection.last_error = None
    connection.scopes = None
    connection.updated_at = connection.disconnected_at
    from src.app.trello.registrations import disconnect_connection_webhooks
    disconnect_connection_webhooks(db, connection.id)
    db.commit()
    log.info("Trello connection %s disconnected by %s", connection.id, getattr(actor, "id", None))
    return public_connection(connection, manage=True)


def pause_connection(db: Session, actor, connection_id) -> dict:
    _reject_demo()
    connection = _connection(db, connection_id, lock=True)
    if connection.status not in {"connected", "degraded"}:
        raise HTTPException(409, "Trello connection cannot be paused")
    connection.status = "paused"
    connection.paused_at = _now()
    connection.updated_at = connection.paused_at
    db.commit()
    return public_connection(connection, manage=True)


def resume_connection(db: Session, actor, connection_id) -> dict:
    _reject_demo()
    connection = _connection(db, connection_id, lock=True)
    if connection.status != "paused":
        raise HTTPException(409, "Trello connection is not paused")
    if not connection.refresh_token_encrypted:
        connection.status = "reauthorisation_required"
        db.commit()
        raise HTTPException(409, "Reauthorise Trello")
    connection.status = "connected"
    connection.paused_at = None
    connection.updated_at = _now()
    db.commit()
    return public_connection(connection, manage=True)

