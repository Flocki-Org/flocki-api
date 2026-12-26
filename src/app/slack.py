"""Single church per configured schema. No ambient tenant selection."""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from collections import defaultdict
from urllib.parse import urlencode
from uuid import uuid4, UUID

import requests
from cryptography.fernet import Fernet
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import Column, Integer, String, JSON, Index, func, select, or_
from sqlalchemy.types import Uuid

from src.app.database import Base, SessionLocal, get_db
from src.app.sermons.access import get_sermon_actor
from src.app.people_flows.service import (User, Group, Flow, Run, Step, Person, has,
                                         eligible, label, check, visible, live)
from src.app.events.models.database.models import EventOccurrence
from src.app.domain_events import outbox
from src.app.slack_rules import compare, current, signed

router = APIRouter(prefix="/integrations/slack", tags=["Slack"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)
BASE_SCOPES = "chat:write,channels:read,groups:read,users:read,groups:history"
EMAIL_SCOPE = "users:read.email"
OUTBOX_POLL_SECONDS = 30
OUTBOX_RETRY_SECONDS = outbox.RETRY_BASE_SECONDS
OUTBOX_MAX_ATTEMPTS = outbox.MAX_ATTEMPTS
OUTBOX_LEASE_SECONDS = outbox.LEASE_SECONDS
log = logging.getLogger(__name__)


class State(Base):
    __tablename__ = "slack_state"
    tenant_id = Column(Uuid(as_uuid=True), primary_key=True)
    key = Column(String, primary_key=True)
    data = Column(JSON, nullable=False)


class Job(Base):
    __tablename__ = "slack_delivery"
    id = Column(String, primary_key=True)
    installation = Column(String, nullable=False)
    kind = Column(String, nullable=False)
    target = Column(Integer, nullable=False)
    created = Column(Integer, nullable=False)
    status = Column(String, index=True, nullable=False)
    data = Column(JSON, nullable=False)
    # Nullable for existing rows and rolling deploys; legacy rows are normalised on pickup.
    next_attempt = Column(Integer)
    attempts = Column(Integer)
    outcome = Column(String(16))
    last_error = Column(String(180))
    correlation_id = Column(String(32))
    provider_message_id = Column(String(64))
    claim_token = Column(String(32))
    lease_expires_at = Column(Integer)
    updated_at = Column(Integer)
    sent_at = Column(Integer)
    __table_args__ = (
        Index("ix_slack_delivery_due", "status", "next_attempt"),
        Index("ix_slack_delivery_lease", "status", "lease_expires_at"),
    )


def read(db, key="config", lock=False):
    from src.app.tenancy.context import current_tenant_id

    tenant_id = current_tenant_id()
    query = select(State).where(State.key == key)
    if tenant_id is not None:
        query = query.where(State.tenant_id == tenant_id)
    if lock:
        query = query.with_for_update()
    row = db.scalar(query)
    return row.data if row else {}


def put(db, key, data):
    from src.app.tenancy.context import require_tenant

    tenant = require_tenant()
    db.merge(State(tenant_id=tenant.id, key=key, data=data))
    db.flush()


def admin(db, actor):
    check(has(db, actor, "integrations.manage"), "Integration permission required", 403)


def setting(name):
    value = os.getenv("FLOCKI_SLACK_"+name)
    check(value, "Slack is not configured on this server", 503)
    return value


def slack(c, method, **payload):
    from src.app.tenancy.context import current_tenant
    tenant = current_tenant()
    if tenant is not None and tenant.is_demo:
        raise HTTPException(409, "External integrations are disabled in demo workspaces")
    token = Fernet(setting("KEY")).decrypt(c["token"].encode()).decode()
    try:
        url = "https://slack.com/api/"+method
        headers = {"Authorization":"Bearer "+token}
        if method in {"users.list", "users.conversations", "conversations.info", "conversations.members"}:
            response = requests.get(url, timeout=6, allow_redirects=False, headers=headers, params=payload)
        else:
            response = requests.post(url, timeout=6, allow_redirects=False, headers=headers, json=payload)
        if response.status_code == 429:
            raise HTTPException(429, "Slack busy", headers={"Retry-After":response.headers.get("Retry-After","60")})
        result = response.json()
    except (requests.RequestException, ValueError):
        raise HTTPException(503, "Slack unavailable") from None
    check(result.get("ok"), "Slack rejected request: "+str(result.get("error","unknown")), 502)
    return result


def pages(c, method, field, **params):
    cursor = ""
    while True:
        page = slack(c, method, limit=200, cursor=cursor, **params)
        yield from page[field]
        cursor = page.get("response_metadata", {}).get("next_cursor")
        if not cursor:
            return


def slack_members(db, c):
    return (u for u in pages(c, "users.list", "members")
            if u.get("team_id") == c["team"] and u["id"] != "USLACKBOT"
            and not any(u.get(k) for k in ("deleted", "is_bot", "is_restricted",
                           "is_ultra_restricted", "is_invited_user", "is_stranger")))


def email_matching(c):
    return EMAIL_SCOPE in c.get("scopes", [])


def normalized_email(value):
    return value.strip().casefold() if isinstance(value, str) and "@" in value else ""


def link_states(db):
    return db.scalars(select(State).where(or_(State.key.like("link:%"), State.key.like("person-link:%"))))


def profile_links(db, config, resolved=None):
    if not config:
        return []
    result = []
    resolved = links(db, config) if resolved is None else resolved
    accounts = {u.person_id: u.id for u in db.scalars(select(User).where(User.person_id.is_not(None)))}
    for row in db.scalars(select(State).where(State.key.like("person-link:%"))):
        link = row.data
        if link.get("install") == config["install"] and link.get("verified"):
            person = db.get(Person, link["person_id"])
            if person:
                valid = bool(valid_person_member(person, link, config))
                uid = accounts.get(person.id) if valid and resolved.get(accounts.get(person.id)) == link["member"] else None
                result.append(dict(person_id=person.id, person=label(person), member=link["member"],
                                   account_uid=uid if link.get("person_identity") else None, valid=valid))
    return result


def snapshot_email_directory(db):
    # The church directory is the source of identity, not the login directory.
    # Accounts are relevant only to prevent replacing existing verified/pending links.
    people = defaultdict(list)
    accounts = {u.person_id: u.id for u in db.scalars(select(User).where(User.person_id.is_not(None)))}
    for person in db.scalars(select(Person).where(*live)):
        if email := normalized_email(person.email):
            people[email].append({"id": person.id, "label": label(person), "uid": accounts.get(person.id)})
    existing = [dict(row.data) for row in link_states(db)]
    return {"people": people, "existing": existing}


def match_email_directory(c, local, slack_directory):
    check(c and email_matching(c), "Reconnect Slack to approve email matching", 409)
    people = local["people"]
    members = defaultdict(list)
    for member in slack_directory:
        email = normalized_email((member.get("profile") or {}).get("email"))
        if email and member.get("id"):
            members[email].append(member)
    existing = [row for row in local["existing"]
                if row.get("install") == c["install"] and
                (row.get("verified") or row.get("expires", 0) > time.time())]
    occupied_users = {row.get("uid") for row in existing}
    occupied_members = {row.get("member") for row in existing}
    occupied_people = {row.get("person_id") for row in existing}
    matches = []
    for email in people.keys() & members.keys():
        if len(people[email]) != 1 or len(members[email]) != 1:
            continue
        person, member = people[email][0], members[email][0]
        if (person["id"] in occupied_people or member["id"] in occupied_members
                or (person["uid"] is not None and person["uid"] in occupied_users)):
            continue
        proof = hmac.new(setting("KEY").encode(), json.dumps(
            [c["install"], "person", person["id"], member["id"], email, person["uid"]]).encode(), hashlib.sha256).hexdigest()
        matches.append(dict(person_id=person["id"], member=member["id"], person=person["label"],
                            slack_name=member.get("real_name") or member.get("name") or member["id"],
                            proof=proof))
    return sorted(matches, key=lambda m: (m["person"].casefold(), m["person_id"]))


def email_matches(db, c):
    return match_email_directory(c, snapshot_email_directory(db), list(slack_members(db, c)))


class EmailMatchSelection(BaseModel):
    proofs: list[str] = Field(min_length=1, max_length=50)


class PersonEmailMatchApproval(BaseModel):
    proof: str = Field(pattern=r"^[0-9a-f]{64}$")


def _profile_link_status(db, actor, person_id):
    """A Person-scoped status, never the full Slack directory or user map."""
    can_manage = has(db, actor, "integrations.manage")
    own = getattr(actor, "enabled", False) and getattr(actor, "person_id", None) == person_id
    check(can_manage or own, "Integration permission required", 403)
    person = db.scalar(select(Person).where(Person.id == person_id, *live))
    check(person, "Person unavailable", 404)
    config = read(db)
    result = dict(person_id=person_id, can_manage=can_manage, connected=bool(config.get("install")),
                  workspace=config.get("name"), email_matching=email_matching(config),
                  has_email=bool(normalized_email(person.email)), state="unlinked", member=None)
    if not result["connected"]:
        result["state"] = "not_connected"
        return result
    link = read(db, f"person-link:{person_id}")
    if link.get("install") == config["install"] and link.get("verified"):
        member = valid_person_member(person, link, config)
        result.update(state="linked" if member else "review_needed", member=member)
        return result
    # A manually verified legacy login link still occupies this Person.
    accounts = db.scalars(select(User.id).where(User.person_id == person_id)).all()
    for uid in accounts:
        legacy = read(db, f"link:{uid}")
        if legacy.get("install") != config["install"]:
            continue
        if legacy.get("verified"):
            result.update(state="linked", member=legacy.get("member"))
            return result
        if legacy.get("expires", 0) > time.time():
            result["state"] = "pending"
    return result


@router.get("/people/{person_id}")
def person_slack_status(person_id: int, db=DB, actor=Actor):
    return _profile_link_status(db, actor, person_id)


@router.get("/people/{person_id}/email-match")
def person_email_match(person_id: int, db=DB, actor=Actor):
    admin(db, actor)
    status = _profile_link_status(db, actor, person_id)
    if status["state"] != "unlinked" or not status["has_email"] or not status["email_matching"]:
        return {"match": None}
    config = read(db)
    local = snapshot_email_directory(db)
    release_request_session(db)
    # Keep the full-directory uniqueness check but return only this Person.
    matches = match_email_directory(config, local, list(slack_members(None, config)))
    return {"match": next((match for match in matches if match["person_id"] == person_id), None)}


@router.post("/people/{person_id}/email-match")
def approve_person_email_match(person_id: int, data: PersonEmailMatchApproval, db=DB, actor=Actor):
    admin(db, actor)
    state = _profile_link_status(db, actor, person_id)
    check(state["state"] == "unlinked", "This person already has a Slack link or pending verification", 409)
    return _apply_email_matches(EmailMatchSelection(proofs=[data.proof]), db, actor, person_id=person_id)


@router.get("/email-matches")
def preview_email_matches(db=DB, actor=Actor):
    admin(db, actor)
    config = read(db)
    check(config and email_matching(config), "Reconnect Slack to approve email matching", 409)
    local = snapshot_email_directory(db)
    release_request_session(db)
    return match_email_directory(config, local, list(slack_members(None, config)))


@router.post("/email-matches")
def apply_email_matches(data: EmailMatchSelection, db=DB, actor=Actor):
    return _apply_email_matches(data, db, actor)


def _apply_email_matches(data, db, actor, *, person_id=None):
    admin(db, actor)
    c = read(db)
    check(c and email_matching(c), "Reconnect Slack to approve email matching", 409)
    actor_id = actor.id
    expected = dict(c)
    bind = release_request_session(db)
    directory = list(slack_members(None, expected))
    db = reopen_request_session(bind)
    try:
        if person_id is not None:
            # The review may take time. Re-authorize the actor in the fresh,
            # tenant-scoped session before approving a profile-specific match.
            from src.app.access.service import lock_access_changes
            lock_access_changes(db)
            fresh_actor = db.get(User, actor_id)
            check(fresh_actor and fresh_actor.enabled, "Integration permission required", 403)
            admin(db, fresh_actor)
        c = read(db, lock=True)
        check(c and email_matching(c) and all(c.get(k) == expected.get(k)
              for k in ("install", "team", "bot", "token")),
              "Slack connection changed. Reload and review the matches again.", 409)
        # Re-read local identities and occupied links under the installation lock
        # after network I/O; never apply a proof against a stale local snapshot.
        current = {m["proof"]: m for m in match_email_directory(c, snapshot_email_directory(db), directory)}
        check(len(set(data.proofs)) == len(data.proofs) and all(p in current and (person_id is None or current[p]["person_id"] == person_id) for p in data.proofs),
              "Matches changed. Reload and review them again.", 409)
        for proof in data.proofs:
            m = current[proof]
            info = dict(member=m["member"], install=c["install"], verified=True,
                        verified_via="email_match", verified_by=actor_id, verified_at=int(time.time()))
            from src.app.domain_events.email_limits import digest
            person = db.get(Person, m["person_id"])
            put(db, f"person-link:{person.id}", dict(info, person_id=person.id,
                email_digest=digest(person.email), person_identity=True))
        db.commit()
        return {"linked": len(data.proofs)}
    finally:
        db.close()


def valid_person_member(person, link, config):
    from src.app.domain_events.email_limits import digest
    if (person is not None and not person.archived_at and person.lifecycle_status != "archived"
            and person.email and link.get("install") == config.get("install")
            and link.get("verified") is True and link.get("person_id") == person.id
            and link.get("email_digest") == digest(person.email)):
        return link.get("member")
    return None


def links(db, c, user_ids=None):
    """Resolve person-owned links through actual account/person relationships.

    Legacy independently verified account links remain valid. Old profile-only
    roster links do not gain account-level capabilities without a new review.
    """
    if not c.get("install"):
        return {}
    states = list(link_states(db))
    mapping = {row.data["uid"]: row.data["member"] for row in states
               if row.key.startswith("link:") and row.data.get("install") == c["install"]
               and row.data.get("verified")}
    # Consider all legacy destinations before filtering to a limited audience.
    occupied = set(mapping.values())
    by_person = {row.data["person_id"]: row.data for row in states
                 if row.key.startswith("person-link:") and row.data.get("person_identity")
                 and row.data.get("install") == c["install"] and row.data.get("person_id")}
    if by_person:
        query = (select(User, Person).join(Person, User.person_id == Person.id)
                 .where(User.enabled.is_(True), User.password.is_not(None), User.password != "",
                        *live, Person.id.in_(by_person)))
        if user_ids is not None:
            query = query.where(User.id.in_(user_ids))
        for user, person in db.execute(query):
            member = valid_person_member(person, by_person[person.id], c)
            if user.id not in mapping and member and member not in occupied:
                mapping[user.id] = member
                occupied.add(member)
    return mapping if user_ids is None else {uid: member for uid, member in mapping.items() if uid in user_ids}


def inspect_channel_members(c, channel, sensitive=True):
    info = slack(c,"conversations.info",channel=channel)["channel"]
    unsafe = ("is_archived", "is_shared", "is_ext_shared", "is_org_shared", "is_pending_ext_shared", "is_im", "is_mpim")
    check(info.get("is_member") and not any(info.get(flag) for flag in unsafe)
          and (not sensitive or info.get("is_private")), "Channel unavailable or unsafe", 422)
    return set(pages(c,"conversations.members","members",channel=channel))-{c["bot"]}


def release_request_session(db):
    """Return the request connection to the pool before Slack network I/O."""
    if db is None or not hasattr(db, "close"):
        return None
    bind = db.get_bind()
    db.commit()
    db.close()
    return bind


def reopen_request_session(bind):
    """Open a fresh tenant-scoped session after Slack I/O."""
    from sqlalchemy.orm import Session
    from src.app.tenancy.session import bind_request_session

    db = Session(bind=bind, autoflush=False, autocommit=False)
    bind_request_session(db)
    return db


def inspect_channel(db, c, owner, channel, sensitive=True, *, assignment=None):
    allowed = eligible(db,[owner],assignment=sensitive if assignment is None else assignment)
    mapping = links(db,c)
    actual = inspect_channel_members(c, channel, sensitive)
    return compare(allowed, mapping, actual)


def inspect_channel_released(db, c, owner, channel, sensitive=True, *, assignment=None):
    allowed = eligible(db,[owner],assignment=sensitive if assignment is None else assignment)
    mapping = links(db,c)
    release_request_session(db)
    actual = inspect_channel_members(c, channel, sensitive)
    return compare(allowed, mapping, actual)


@router.get("")
def status(db=DB, actor=Actor):
    c = read(db)
    manage = has(db,actor,"integrations.manage")
    resolved = links(db, c, None if manage else {actor.id})
    result = dict(manage=manage, workspace=c.get("name"),
                  linked=actor.id in resolved,
                  muted=read(db,"mute:"+str(actor.id)).get("value",False))
    if result["manage"]:
        result.update(email_matching=email_matching(c), enabled=c.get("enabled",False), routes=c.get("routes",[]), fields=c.get("fields",{}),
                      channel_mappings=channel_mappings(c),
                      accounts=resolved, profile_links=profile_links(db, c, resolved),
                      users={u.id:label(u) for u in db.scalars(select(User).where(User.enabled.is_(True)))},
                      owners={f"group:{x.id}":x.name for x in db.scalars(select(Group))},
                      flows={x.id:x.name for x in db.scalars(select(Flow))},
                      jobs=[dict(id=j.id,kind=j.kind,status=j.status,created=j.created)
                            for j in db.scalars(select(Job).order_by(Job.created.desc()).limit(30))])
    return result


def fetch_directory(c):
    return dict(channels={x["id"]:x["name"] for x in pages(c,"users.conversations","channels",
        types="public_channel,private_channel",exclude_archived=True) if not x.get("is_shared")},
        members={u["id"]:u.get("real_name") or u["name"] for u in slack_members(None, c)})


@router.get("/directory")
def directory(db=DB, actor=Actor):
    admin(db,actor)
    c = read(db)
    check(c,"Connect Slack first")
    release_request_session(db)
    return fetch_directory(c)


class Route(BaseModel):
    owner: str = Field(pattern=r"^group:[1-9][0-9]*$")
    kind: str = Field(pattern="^(plan|task)$")
    channel: str = Field("",pattern="^([CG][A-Z0-9]+)?$")
    recipients: list[int] = Field(default_factory=list)
    private: bool = False
    trusted_only: bool | None = None


class ChannelMapping(BaseModel):
    owner: str = Field(pattern=r"^group:[1-9][0-9]{0,9}$")
    channel: str = Field(pattern=r"^[CG][A-Z0-9]{1,32}$")
    trusted_only: bool = True


class ChannelMappingsInput(BaseModel):
    mappings: list[ChannelMapping] = Field(max_length=200)


def channel_mappings(config):
    """Read approvals; old task/plan routes are migration input, not new triggers."""
    if "channel_mappings" in config:
        return [m for m in config["channel_mappings"] if m["owner"].startswith("group:")]
    approvals = {}
    for route in config.get("routes", []):
        owner, channel = route.get("owner"), route.get("channel")
        if route.get("private") or not (owner or "").startswith("group:") or not channel:
            continue
        key = (owner, channel)
        strict = trusted_only(route) or approvals.get(key, {}).get("trusted_only", False)
        approvals[key] = dict(owner=owner, channel=channel, trusted_only=strict)
    return list(approvals.values())


def mapped_channel(config, owner, channel):
    return next((row for row in channel_mappings(config)
                 if row["owner"] == owner and row["channel"] == channel), None)


def validate_mapping_owner(db, owner):
    kind, raw_id = owner.split(":", 1)
    pk = int(raw_id)
    check(pk <= 2_147_483_647, "Choose an active Flocki group", 422)
    row = db.get(Group, pk)
    check(row and row.status == "active" and not row.archived_at,
          "Choose an active Flocki group", 422)


@router.post("/settings/channel-mappings")
def save_channel_mappings(data: ChannelMappingsInput, db=DB, actor=Actor):
    admin(db, actor)
    config = read(db, lock=True)
    check(config.get("install"), "Connect Slack first", 422)
    check(len({(m.owner, m.channel) for m in data.mappings}) == len(data.mappings),
          "This group is already mapped to that channel", 422)
    for owner in {m.owner for m in data.mappings}:
        validate_mapping_owner(db, owner)
    mappings = [mapping.model_dump() for mapping in data.mappings]
    # Do not rotate the old task generation or create event routes. Delivery and
    # existing button callbacks verify the current approval when used.
    put(db, "config", {**config, "channel_mappings": mappings})
    db.commit()
    return {"channel_mappings": mappings}


@router.post("/settings/review-mapping")
def review_channel_mapping(data: ChannelMapping, db=DB, actor=Actor):
    admin(db, actor)
    config = read(db)
    check(config.get("install"), "Connect Slack first", 422)
    validate_mapping_owner(db, data.owner)
    return inspect_channel_released(db, config, data.owner, data.channel, data.trusted_only, assignment=False)


class Config(BaseModel):
    routes: list[Route]
    fields: dict[int,list[str]]
    enabled: bool


@router.put("")
def save(data:Config, db=DB, actor=Actor):
    admin(db,actor)
    c=read(db,lock=True)
    check(c,"Connect first")
    if data.enabled:
        check(len(setting("CONSUMER_KEY"))>=32,"Slack callback signing key is missing",503)
        from src.app.tenancy.links import tenant_link_origin
        origin = tenant_link_origin() or setting("WEB_ORIGIN")
        check(origin.startswith("https://"),"Set HTTPS web origin",503)
    check(len(set((r.owner,r.kind) for r in data.routes))==len(data.routes),"Duplicate routing rule")
    for r in data.routes:
        check(r.private or r.channel,"Choose a channel")
        if r.private:
            check(r.recipients and set(r.recipients)<=eligible(db,[r.owner]),"Select active members")
    put(db,"config",{**c,**data.model_dump(mode="json"),"generation":uuid4().hex})
    db.commit()


@router.post("/settings/{op}")
def change(op:str, data:dict, db=DB, actor=Actor):
    uid=actor.id
    if op=="mute":
        put(db,"mute:"+str(uid),{"value":bool(data["value"])})
        db.commit()
        return
    if op=="verify":
        key="link:"+str(uid)
        link=read(db,key,True)
        check(link.get("expires",0)>time.time() and hmac.compare_digest(link["code"],hashlib.sha256(
            str(data.get("code","")).encode()).hexdigest()),"Invalid or expired verification code",422)
        put(db,key,{**link,"verified":True,"expires":0})
        db.commit()
        return
    admin(db,actor)
    c=read(db,lock=True)
    if op in ("connect", "reconnect"):
        reconnect = op == "reconnect"
        check(bool(c) == reconnect, "Restart connection", 409)
        state=secrets.token_urlsafe()
        scope = BASE_SCOPES + "," + EMAIL_SCOPE
        put(db,"oauth:"+str(uid),dict(state=state,expires=time.time()+600,install=c.get("install")))
        db.commit()
        return "https://slack.com/oauth/v2/authorize?"+urlencode(dict(state=state,
            client_id=setting("CLIENT_ID"),redirect_uri=setting("REDIRECT"),scope=scope))
    if op=="authorize":
        key="oauth:"+str(uid)
        pending=read(db,key,True)
        check(pending.get("expires",0)>time.time() and data.get("state")==pending["state"]
              and c.get("install")==pending.get("install"), "Restart connection")
        expected = dict(c) if c else {}
        bind = release_request_session(db)
        try:
            res=requests.post("https://slack.com/api/oauth.v2.access",timeout=8,allow_redirects=False,
                data=dict(client_id=setting("CLIENT_ID"),client_secret=setting("CLIENT_SECRET"),
                          redirect_uri=setting("REDIRECT"),code=data.get("code"))).json()
        except (requests.RequestException, ValueError):
            raise HTTPException(503, "Slack unavailable") from None
        check(res.get("ok") and res.get("team") and res.get("bot_user_id") and res.get("access_token"),
              "Slack authorisation failed",422)
        scopes = [scope.strip() for scope in (res.get("scope") or "").split(",") if scope.strip()]
        if expected:
            check(expected["team"] == res["team"]["id"] and expected["bot"] == res["bot_user_id"],
                  "Choose the Slack workspace already connected to Flocki", 409)
            check((set(BASE_SCOPES.split(",")) | {EMAIL_SCOPE}) <= set(scopes),
                  "Slack did not grant the requested permissions. Existing connection unchanged.", 422)
        token = Fernet(setting("KEY")).encrypt(res["access_token"].encode()).decode()
        db = reopen_request_session(bind)
        try:
            pending=read(db,key,True)
            c=read(db,lock=True)
            check(pending.get("expires",0)>time.time() and data.get("state")==pending["state"]
                  and c.get("install")==pending.get("install"), "Restart connection")
            put(db,key,{})
            put(db,"config",dict(c or dict(team=res["team"]["id"], name=res["team"]["name"],
                bot=res["bot_user_id"], install=uuid4().hex), token=token, scopes=scopes))
            db.commit()
        finally:
            db.close()
        return
    if op=="disconnect" and c:
        config = dict(c)
        bind = release_request_session(db)
        slack(config,"auth.revoke")
        db = reopen_request_session(bind)
        try:
            put(db,"config",{})
            db.commit()
        finally:
            db.close()
        return
    if op=="test" and c:
        config = dict(c)
        channel = data.get("channel")
        release_request_session(db)
        check(channel in fetch_directory(config)["channels"],"Unavailable channel",422)
        slack(config,"chat.postMessage",channel=channel,text="Flocki test message")
        return
    if op=="review" and c:
        r=Route.model_validate(data)
        return inspect_channel_released(db,c,r.owner,r.channel,r.kind=="task" and trusted_only(r.model_dump()))
    if op == "unlink-profile" and c:
        pid = data.get("person_id")
        check(type(pid) is int and pid > 0, "Choose a linked profile", 422)
        put(db, f"person-link:{pid}", {})
    elif op in ("link","unlink") and c:
        user=int(data["uid"])
        key="link:"+str(user)
        if op=="unlink":
            put(db,key,{})
            account = db.get(User, user)
            if account and account.person_id:
                person_key = f"person-link:{account.person_id}"
                if read(db, person_key).get("person_identity"):
                    put(db, person_key, {})
        else:
            check(user not in links(db, c, {user}), "Unlink the existing Slack account first", 409)
            member=data["member"]
            user_row = db.get(User,user)
            occupied = any(x.data.get("install")==c["install"] and x.data.get("member")==member and x.key!=key
                           for x in link_states(db))
            muted = read(db,"mute:"+str(user)).get("value")
            config = dict(c)
            bind = release_request_session(db)
            check(member in fetch_directory(config)["members"] and user_row,"Account unavailable")
            check(not occupied,"Already linked")
            check(not muted,"Direct messages disabled",422)
            code=secrets.token_hex(10)
            slack(config,"chat.postMessage",channel=member,text="Enter this code in Flocki Slack settings: "+code)
            db = reopen_request_session(bind)
            try:
                current_config = read(db, lock=True)
                check(current_config.get("install") == config["install"], "Slack connection changed", 409)
                check(user not in links(db, current_config, {user}), "Unlink the existing Slack account first", 409)
                check(not any(x.data.get("install")==config["install"] and x.data.get("member")==member
                              and x.key!=key for x in link_states(db)), "Already linked", 409)
                put(db,key,dict(uid=user,install=config["install"],member=member,expires=time.time()+600,
                                code=hashlib.sha256(code.encode()).hexdigest()))
                db.commit()
            finally:
                db.close()
            return
    elif op=="retry" and c:
        row=db.get(Job,data["id"],with_for_update=True)
        check(row and row.status in ("pending","blocked","failed") and row.installation==c["install"],"Cannot retry")
        row.status="pending"
        row.next_attempt=int(time.time())
        row.attempts=0
    else:
        raise HTTPException(404)
    db.commit()


def capture(db,kind,target,delay=0,**data):
    if not os.getenv("FLOCKI_SLACK_KEY"):
        return
    c=read(db)
    if not c.get("enabled"):
        return
    job_id=uuid4().hex
    if kind=="plan":
        put(db,"latest:"+str(target),{"id":job_id})
    now = int(time.time())
    db.add(Job(id=job_id,installation=c["install"],kind=kind,target=target,created=now,
               status="pending", next_attempt=now+delay, attempts=0,
               data=dict(**data,generation=c["generation"])))


class ChannelMembershipMismatch(HTTPException):
    def __init__(self, channel):
        super().__init__(422, "Membership mismatch")
        self.channel = channel


def channel_rule(c, kind, owner):
    return next((r for r in c["routes"] if r["owner"] == owner and r["kind"] == kind), None)


def trusted_only(route):
    value = route.get("trusted_only")
    return route.get("kind") != "plan" if value is None else value


def audience(db,c,kind,owner):
    if not owner.startswith(("group:", "user:")):
        return []
    mapping=links(db,c)
    allowed=eligible(db,[owner],assignment=kind=="task")
    if owner.startswith("user:"):
        recipients=allowed
    else:
        route=channel_rule(c,kind,owner)
        if not route:
            return []
        if not route["private"]:
            channel=route["channel"]
            approval = mapped_channel(c, owner, channel)
            if not approval:
                return []
            strict = trusted_only(route) or ("channel_mappings" in c and approval["trusted_only"])
            diff=inspect_channel(db,c,owner,channel,kind=="task" and strict)
            if strict and diff["extra"]:
                raise ChannelMembershipMismatch(channel)
            check(not strict or allowed, "Membership mismatch", 422)
            return [channel]
        recipients=allowed.intersection(route["recipients"])
    return sorted(mapping[i] for i in recipients if i in mapping and not read(db,"mute:"+str(i)).get("value"))


def section(text):
    return dict(type="section", text=dict(type="plain_text", text=text))


def heading(title):
    return dict(type="header", text=dict(type="plain_text", text=title))


def open_link(origin, path):
    return dict(type="section", text=dict(type="mrkdwn", text="<"+origin+path+"|Open in Flocki>"))


def legacy_step_notice_summary(config, run, detail):
    # These pre-cutover jobs notify, rather than assign, the recipient.
    # Task instructions remain in the permission-checked Flocki view.
    from src.app.domain_events.content import bounded, date_label, field
    fields = config.get("fields", {}).get(str(run.flow), [])
    return bounded([field("Person", detail["person"]) if "name" in fields else "",
                    field("Flow", detail["flow"]), field("Due", date_label(detail["due"]))])


def publish_step_notice(db, c, j, run, step, origin):
    # Drain pre-migration jobs only. New DMs use the domain dispatcher.
    from src.app.people_flows.service import notification_step
    from src.app.domain_events.flow_rules import ENTER, step_rules

    data = j.data
    flow = db.get(Flow, run.flow)
    if run.status != "active" or not flow or flow.revision != data["revision"]:
        return "obsolete"
    uid = data["recipient"]
    key = f"user:{uid}"
    if (not any(r.enabled and r.event_type == ENTER and r.target_kind == "slack_dm"
                and r.target_id == str(uid) for r in step_rules(db, step.id))
            or uid not in eligible(db, [key])
            or not notification_step(db, db.get(User, uid), data["entry"])):
        return "obsolete"
    dest = links(db, c).get(uid)
    if not dest or read(db, "mute:"+str(uid)).get("value"):
        return "skipped"

    owner = run.assignee or step.owner
    route = next((r for r in c["routes"] if r["kind"] == "task" and r["owner"] == owner), None)
    # Only dedupe against an assignment to the same DM, not a channel post.
    if owner and (owner.startswith("user:") or (route and route["private"])):
        if dest in audience(db, c, "task", owner):
            return "deduplicated"

    detail = notification_step(db, db.get(User, uid), data["entry"])
    summary = legacy_step_notice_summary(c, run, detail)
    slack(c, "chat.postMessage", channel=dest, text="People Flow notification",
          blocks=[heading(step.name), section(summary or "People Flow notification"),
                  open_link(origin, f"/notifications/flow-step/{data['entry']}")],
          unfurl_links=False, unfurl_media=False)
    return "sent"


def publish(db,c,j):
    from src.app.people_flows.service import person
    data=j.data
    from src.app.tenancy.links import tenant_link_origin
    origin = (tenant_link_origin() or setting("WEB_ORIGIN")).rstrip("/")
    if j.kind=="plan":
        plan=db.get(EventOccurrence,j.target,with_for_update=True)
        if not current(plan,data["digest"]) or read(db,"latest:"+str(j.target)).get("id")!=j.id:
            return "obsolete"
        owner="group:"+str(plan.worship_team_group_id)
        if not plan.worship_team_group_id:
            return "blocked"
        from src.app.domain_events.content import bounded, service_lines
        text = "\n".join(filter(None, ("Service plan ready", bounded(service_lines(db, plan)))))
        path=f"/services/{plan.series_id}/{plan.original_date}"
    else:
        run=db.get(Run,j.target,with_for_update=True)
        if not run or run.version!=data["version"]:
            return "obsolete"
        step=db.get(Step,run.step)
        if j.kind=="step_notice":
            return publish_step_notice(db,c,j,run,step,origin)
        thread_key="thread:"+str(run.id)
        prior=read(db,thread_key)
        if j.kind=="task" and prior and prior["install"]==c["install"] and prior["version"]!=run.version:
            for msg in prior["messages"]:
                slack(c,"chat.update",channel=msg["channel"],ts=msg["ts"],blocks=[],
                      text="Task completed" if data.get("done") else "Task changed")
            put(db,thread_key,{})
        if run.status!="active":
            return "closed"
        p=person(db,run.person)
        owner=run.assignee or step.owner
        if not owner:
            return "blocked"
        fields=c["fields"].get(str(run.flow),[])
        text=("Assigned to you" if owner.startswith("user:") else "Shared task")+f" · T-{run.id}"
        if "name" in fields:
            text+=" · "+label(p)
        if "instructions" in fields:
            text+="\n"+step.instructions
        path="/people/my-tasks"
    kind = "plan" if j.kind == "plan" else "task"
    route = channel_rule(c, kind, owner)
    relaxed_task = kind == "task" and route and not route["private"] and not trusted_only(route)
    if relaxed_task and j.kind == "comment":
        return "obsolete"
    try:
        channels=audience(db,c,kind,owner)
    except ChannelMembershipMismatch as exc:
        # Only an eligible channel mapping can receive the warning; never include task details.
        if j.kind in ("plan", "task") and j.data.get("membership_notice") != exc.channel:
            slack(c, "chat.postMessage", channel=exc.channel,
                  text="Flocki hid a message because this channel’s membership doesn’t match the Flocki group. Ask a Flocki admin to review the Slack channel mapping.",
                  mrkdwn=False, unfurl_links=False, unfurl_media=False)
            j.data = {**j.data, "membership_notice": exc.channel}
        return "blocked"
    if not channels:
        return "blocked"
    if relaxed_task:
        slack(c, "chat.postMessage", channel=channels[0],
              text="There’s a People Flow task to review in Flocki.",
              blocks=[section("There’s a People Flow task to review in Flocki."),
                      open_link(origin, "/people/my-tasks")],
              unfurl_links=False, unfurl_media=False)
        return "sent"
    if j.kind=="comment":
        from src.app.people_flows.models import CardComment
        item=db.get(CardComment,data["comment"])
        if not share_available(db,run) or not item or "comments" not in fields or prior.get("version")!=run.version or prior.get("install")!=c["install"]:
            return "obsolete"
        if prior.get("job") and db.get(Job,prior["job"]).data["generation"]!=c["generation"]:
            return "obsolete"
        posted = set(j.data.get("posted_replies", []))
        for msg in prior["messages"]:
            if msg["channel"] in channels and msg["channel"] not in posted:
                slack(c,"chat.postMessage",channel=msg["channel"],thread_ts=msg["ts"],
                      text=item.body,mrkdwn=False,parse="none",unfurl_links=False,unfurl_media=False)
                posted.add(msg["channel"])
                j.data = {**j.data, "posted_replies": sorted(posted)}
        return "sent"
    posted = j.data.get("posted_tasks", {})
    for dest in channels:
        if j.kind == "task" and dest in posted:
            continue
        sent_key=f"sent:{j.target}:{dest}:{c['install']}"
        if j.kind=="plan" and read(db,sent_key).get("digest")==data["digest"]:
            continue
        blocks=[section(text[:2900]), open_link(origin,path)]
        if j.kind=="task":
            blocks.insert(0, heading(step.name))
            blocks.append(dict(type="actions",elements=[dict(type="button",action_id="complete",
                          value=j.id,text=dict(type="plain_text",text="Task complete"))]))
        res=slack(c,"chat.postMessage",channel=dest,blocks=blocks,
                  text=(step.name + "\n" if j.kind=="task" else "") + text[:2900], mrkdwn=False,
                  unfurl_links=False,unfurl_media=False)
        if j.kind=="plan":
            put(db,sent_key,{"digest":data["digest"]})
        if j.kind=="task":
            message = dict(channel=res["channel"],ts=res["ts"])
            posted = {**posted, dest: message}
            j.data = {**j.data, "posted_tasks": posted}
            # Keep acknowledged destinations recoverable if another destination fails.
            put(db,thread_key,dict(install=c["install"],version=run.version,
                                   messages=list(posted.values()),job=j.id))
            put(db,"msg:"+message["channel"]+":"+message["ts"],{"run":run.id})
    return "sent"


def prepare_publish(db, c, j):
    """Read current eligibility and build a send plan. No Slack I/O."""
    from src.app.people_flows.service import person
    data = j.data
    from src.app.tenancy.links import tenant_link_origin
    origin = (tenant_link_origin() or setting("WEB_ORIGIN")).rstrip("/")
    plan = {"kind": j.kind, "job_id": j.id, "config": c, "origin": origin, "data": dict(data),
            "ops": [], "writes": []}
    if j.kind == "plan":
        occ = db.get(EventOccurrence, j.target)
        if not current(occ, data["digest"]) or read(db, "latest:"+str(j.target)).get("id") != j.id:
            return "obsolete"
        owner = "group:"+str(occ.worship_team_group_id)
        if not occ.worship_team_group_id:
            return "blocked"
        from src.app.domain_events.content import bounded, service_lines
        plan.update(text="\n".join(filter(None, ("Service plan ready", bounded(service_lines(db, occ))))),
                    path=f"/services/{occ.series_id}/{occ.original_date}", owner=owner, target=j.target)
    else:
        run = db.get(Run, j.target)
        if not run or run.version != data["version"]:
            return "obsolete"
        step = db.get(Step, run.step)
        if j.kind == "step_notice":
            return prepare_step_notice(db, c, j, run, step, origin)
        prior = read(db, "thread:"+str(run.id))
        plan.update(run_id=run.id, version=run.version, prior=prior, thread_key="thread:"+str(run.id))
        if j.kind == "task" and prior and prior["install"] == c["install"] and prior["version"] != run.version:
            for msg in prior["messages"]:
                plan["ops"].append(("chat.update", dict(channel=msg["channel"], ts=msg["ts"], blocks=[],
                    text="Task completed" if data.get("done") else "Task changed")))
            plan["writes"].append(("clear_thread", plan["thread_key"]))
        if run.status != "active":
            return "closed" if not plan["ops"] else plan
        owner = run.assignee or step.owner
        if not owner:
            return "blocked"
        fields = c["fields"].get(str(run.flow), [])
        text = ("Assigned to you" if owner.startswith("user:") else "Shared task")+f" · T-{run.id}"
        if "name" in fields:
            text += " · "+label(person(db, run.person))
        if "instructions" in fields:
            text += "\n"+step.instructions
        plan.update(text=text, path="/people/my-tasks", owner=owner, fields=fields, step_name=step.name,
                    target=j.target)
        if j.kind == "comment":
            from src.app.people_flows.models import CardComment
            item = db.get(CardComment, data["comment"])
            if (not share_available(db, run) or not item or "comments" not in fields
                    or prior.get("version") != run.version or prior.get("install") != c["install"]):
                return "obsolete"
            if prior.get("job") and db.get(Job, prior["job"]).data["generation"] != c["generation"]:
                return "obsolete"
            plan.update(comment=item.body, posted=set(data.get("posted_replies", [])))
    kind = "plan" if j.kind == "plan" else "task"
    route = channel_rule(c, kind, plan["owner"])
    relaxed = kind == "task" and route and not route["private"] and not trusted_only(route)
    if relaxed and j.kind == "comment":
        return "obsolete"
    plan["audience"] = snapshot_audience(db, c, kind, plan["owner"])
    plan["relaxed"] = relaxed
    plan["posted_tasks"] = dict(data.get("posted_tasks", {}))
    plan["sent_digests"] = {}
    if j.kind == "plan":
        for dest in plan["audience"].get("channel") or []:
            plan["sent_digests"][dest] = read(db, f"sent:{j.target}:{dest}:{c['install']}").get("digest")
    return plan


def prepare_step_notice(db, c, j, run, step, origin):
    from src.app.people_flows.service import notification_step
    from src.app.domain_events.flow_rules import ENTER, step_rules

    data = j.data
    flow = db.get(Flow, run.flow)
    if run.status != "active" or not flow or flow.revision != data["revision"]:
        return "obsolete"
    uid = data["recipient"]
    key = f"user:{uid}"
    if (not any(r.enabled and r.event_type == ENTER and r.target_kind == "slack_dm"
                and r.target_id == str(uid) for r in step_rules(db, step.id))
            or uid not in eligible(db, [key])
            or not notification_step(db, db.get(User, uid), data["entry"])):
        return "obsolete"
    dest = links(db, c).get(uid)
    if not dest or read(db, "mute:"+str(uid)).get("value"):
        return "skipped"
    owner = run.assignee or step.owner
    route = next((r for r in c["routes"] if r["kind"] == "task" and r["owner"] == owner), None)
    detail = notification_step(db, db.get(User, uid), data["entry"])
    summary = legacy_step_notice_summary(c, run, detail)
    plan = {"kind": "step_notice", "config": c, "dest": dest, "step_name": step.name, "text": summary,
            "origin": origin, "entry": data["entry"], "ops": [], "writes": []}
    if owner and (owner.startswith("user:") or (route and route["private"])):
        plan["audience"] = snapshot_audience(db, c, "task", owner)
        plan["dedupe_dest"] = dest
    return plan


def snapshot_audience(db, c, kind, owner):
    if not owner.startswith(("group:", "user:")):
        return {"channels": []}
    mapping = links(db, c)
    allowed = eligible(db, [owner], assignment=kind == "task")
    if owner.startswith("user:"):
        recipients = allowed
        dests = sorted(mapping[i] for i in recipients if i in mapping and not read(db, "mute:"+str(i)).get("value"))
        return {"channels": dests}
    route = channel_rule(c, kind, owner)
    if not route:
        return {"channels": []}
    if not route["private"]:
        channel = route["channel"]
        approval = mapped_channel(c, owner, channel)
        if not approval:
            return {"channels": []}
        strict = trusted_only(route) or ("channel_mappings" in c and approval["trusted_only"])
        return {"inspect": True, "channel": channel, "strict": strict, "kind": kind,
                "allowed": allowed, "mapping": mapping, "owner": owner}
    recipients = allowed.intersection(route["recipients"])
    dests = sorted(mapping[i] for i in recipients if i in mapping and not read(db, "mute:"+str(i)).get("value"))
    return {"channels": dests}


def resolve_audience(plan):
    audience = plan.get("audience") or {}
    if not audience.get("inspect"):
        return audience.get("channels") or []
    actual = inspect_channel_members(plan["config"], audience["channel"],
                                     audience["kind"] == "task" and audience["strict"])
    diff = compare(audience["allowed"], audience["mapping"], actual)
    if audience["strict"] and diff["extra"]:
        raise ChannelMembershipMismatch(audience["channel"])
    check(not audience["strict"] or audience["allowed"], "Membership mismatch", 422)
    return [audience["channel"]]


def execute_publish(plan):
    c = plan["config"]
    if plan["kind"] == "step_notice":
        if plan.get("dedupe_dest") and plan["dedupe_dest"] in resolve_audience(plan):
            return "deduplicated"
        slack(c, "chat.postMessage", channel=plan["dest"], text="Flocki update",
              blocks=[heading(plan["step_name"]), section(plan.get("text") or "People Flow notification"),
                      open_link(plan["origin"], f"/notifications/flow-step/{plan['entry']}")],
              unfurl_links=False, unfurl_media=False)
        return "sent"
    for method, payload in plan.get("ops") or []:
        slack(c, method, **payload)
    try:
        channels = resolve_audience(plan)
    except ChannelMembershipMismatch as exc:
        if plan["kind"] in ("plan", "task") and plan["data"].get("membership_notice") != exc.channel:
            slack(c, "chat.postMessage", channel=exc.channel,
                  text="Flocki hid a message because this channel’s membership doesn’t match the Flocki group. Ask a Flocki admin to review the Slack channel mapping.",
                  mrkdwn=False, unfurl_links=False, unfurl_media=False)
            plan["membership_notice"] = exc.channel
        return "blocked"
    if not channels:
        return "blocked"
    if plan.get("relaxed"):
        slack(c, "chat.postMessage", channel=channels[0],
              text="There’s a People Flow task to review in Flocki.",
              blocks=[section("There’s a People Flow task to review in Flocki."),
                      open_link(plan["origin"], "/people/my-tasks")],
              unfurl_links=False, unfurl_media=False)
        return "sent"
    if plan["kind"] == "comment":
        posted = set(plan.get("posted") or [])
        for msg in plan["prior"]["messages"]:
            if msg["channel"] in channels and msg["channel"] not in posted:
                slack(c, "chat.postMessage", channel=msg["channel"], thread_ts=msg["ts"],
                      text=plan["comment"], mrkdwn=False, parse="none", unfurl_links=False, unfurl_media=False)
                posted.add(msg["channel"])
                plan["posted"] = posted
        return "sent"
    posted = plan.get("posted_tasks") or {}
    for dest in channels:
        if plan["kind"] == "task" and dest in posted:
            continue
        if plan["kind"] == "plan" and plan["sent_digests"].get(dest) == plan["data"]["digest"]:
            continue
        blocks = [section(plan["text"][:2900]), open_link(plan["origin"], plan["path"])]
        if plan["kind"] == "task":
            blocks.insert(0, heading(plan["step_name"]))
            blocks.append(dict(type="actions", elements=[dict(type="button", action_id="complete",
                          value=plan["job_id"], text=dict(type="plain_text", text="Task complete"))]))
        res = slack(c, "chat.postMessage", channel=dest, blocks=blocks,
                    text=(plan["step_name"] + "\n" if plan["kind"] == "task" else "") + plan["text"][:2900],
                    mrkdwn=False,
                    unfurl_links=False, unfurl_media=False)
        if plan["kind"] == "plan":
            plan.setdefault("writes", []).append(("sent", dest, plan["data"]["digest"]))
        if plan["kind"] == "task":
            message = dict(channel=res["channel"], ts=res["ts"])
            posted = {**posted, dest: message}
            plan["posted_tasks"] = posted
            plan["provider_message_id"] = res.get("ts")
    return "sent"


def apply_publish(db, job, plan, status):
    if plan.get("membership_notice"):
        job.data = {**job.data, "membership_notice": plan["membership_notice"]}
    if plan.get("posted") is not None:
        job.data = {**job.data, "posted_replies": sorted(plan["posted"])}
    if plan.get("posted_tasks"):
        job.data = {**job.data, "posted_tasks": plan["posted_tasks"]}
        put(db, plan["thread_key"], dict(install=plan["config"]["install"], version=plan["version"],
                                         messages=list(plan["posted_tasks"].values()), job=job.id))
        for message in plan["posted_tasks"].values():
            put(db, "msg:"+message["channel"]+":"+message["ts"], {"run": plan["run_id"]})
    for write in plan.get("writes") or []:
        if write[0] == "clear_thread":
            put(db, write[1], {})
        elif write[0] == "sent":
            put(db, f"sent:{plan['target']}:{write[1]}:{plan['config']['install']}", {"digest": write[2]})
    if plan.get("provider_message_id"):
        job.provider_message_id = str(plan["provider_message_id"])[:64]
    return status


def interact(db,c,data):
    from src.app.people_flows import router as flows
    from src.app.people_flows.schemas import Move, CommentInput
    from src.app.people_flows.service import steps
    check(data.get("team")==c["team"],"Wrong workspace",403)
    uid=next((i for i,m in links(db,c).items() if m==data["user"]),None)
    check(uid,"Unlinked",403)
    actor=db.get(User,uid)
    check(actor and visible(db,actor),"Forbidden",403)
    channel,ts=data["channel"],data["ts"]
    rid=read(db,"msg:"+channel+":"+ts).get("run")
    check(rid,"Unknown thread",404)
    run=db.get(Run,rid)
    thread=read(db,"thread:"+str(rid))
    check(run and run.status=="active" and thread.get("version")==run.version
          and thread["install"]==c["install"] and dict(channel=channel,ts=ts) in thread["messages"],
          "Stale task")
    job=db.get(Job,thread["job"])
    check(job.data["generation"]==c["generation"],"Routing changed")
    owner=run.assignee or db.get(Step,run.step).owner
    check(owner and owner in flows.assignment_keys(db,actor),"Not assigned",403)
    flow=db.get(Flow,run.flow)
    check(flow.revision==job.data["revision"],"Workflow changed")
    if data.get("button"):
        if channel.startswith(("C", "G")):
            check(channel in audience(db, c, "task", owner), "Channel no longer approved", 403)
        check(data["button"]==job.id,"Stale button")
        operation="complete" if len(steps(db,flow))-len(run.credits)==1 else "advance"
        flows.record(db,actor,Move(command=UUID(job.id),version=run.version,
                     revision=flow.revision,operation=operation),rid=rid)
    else:
        check("comments" in c["fields"].get(str(flow.id),[]) and channel in audience(db,c,"task",owner),
              "Comments unavailable",403)
        key="event:"+data["event"]
        if read(db,key):
            return
        from src.app.tenancy.context import require_tenant
        db.add(State(tenant_id=require_tenant().id, key=key, data={"source":"slack"}))
        db.info["slack_inbound"]=True
        flows.add_comment(rid,CommentInput(version=run.version,body=data["text"]),db,actor)


@router.post("/deliver")
async def deliver(request:Request,db=DB):
    # Inbound Slack stays disabled until workspace-to-tenant mapping is verified.
    raise HTTPException(404, "Not found")


def process(db, data):
    # Already-enqueued outbound callbacks from the old Worker can be acknowledged
    # during rollout. Only the outbox may deliver these rows now.
    if not isinstance(data, dict) or "id" in data:
        return {"status": "ignored"}
    c = read(db)
    if not c.get("enabled"):
        return {"status": "paused"}
    try:
        interact(db, c, data)
    except HTTPException as exc:
        if exc.status_code >= 500 or exc.status_code == 429:
            raise
        db.rollback()
        return {"status": "denied"}
    return {"status": "processed"}


def _job_finish(job, status, now, *, error=None, provider_message_id=None):
    job.status = status
    job.outcome = outbox.outcome_for_status(status if status != "queued" else "pending")
    if status in {"obsolete", "closed"}:
        job.outcome = outbox.OUTCOME_CANCELLED
    elif status in {"blocked", "failed"}:
        job.outcome = outbox.OUTCOME_PERMANENT
    elif status in {"skipped", "deduplicated"}:
        job.outcome = outbox.OUTCOME_SKIPPED
    elif status == "sent":
        job.outcome = outbox.OUTCOME_SENT
        job.sent_at = now
        if provider_message_id:
            job.provider_message_id = str(provider_message_id)[:64]
    job.last_error = outbox.sanitise_error(error) if error else None
    job.updated_at = now
    job.claim_token = None
    job.lease_expires_at = None


def _job_retry(job, now, retry_after=None, error=None):
    job.attempts = (job.attempts or 0) + 1
    job.last_error = outbox.sanitise_error(error or "transient slack failure")
    job.updated_at = now
    job.claim_token = None
    job.lease_expires_at = None
    if job.attempts >= OUTBOX_MAX_ATTEMPTS:
        _job_finish(job, "failed", now, error=job.last_error)
        return job.status
    job.status = "pending"
    job.outcome = outbox.OUTCOME_TRANSIENT
    job.next_attempt = now + outbox.retry_delay(job.attempts, retry_after)
    return job.status


def recover_expired_jobs(db, now):
    rows = list(db.scalars(select(Job).where(
        Job.status.in_(("pending", "queued")), Job.claim_token.is_not(None),
        Job.lease_expires_at.is_not(None), Job.lease_expires_at <= now,
    ).with_for_update(skip_locked=True)))
    for job in rows:
        job.claim_token = None
        job.lease_expires_at = None
        job.updated_at = now
    return len(rows)


def claim_outbox_one(db, now=None):
    now = int(time.time()) if now is None else now
    recover_expired_jobs(db, now)
    c = read(db)
    if not c.get("enabled"):
        return None
    due = func.coalesce(Job.next_attempt, Job.created)
    job = db.scalar(select(Job).where(
        Job.status.in_(("pending", "queued")), due <= now,
        or_(Job.lease_expires_at.is_(None), Job.lease_expires_at <= now),
    ).order_by(due, Job.created, Job.id).limit(1).with_for_update(skip_locked=True))
    if not job:
        return None
    if job.installation != c["install"] or job.data["generation"] != c["generation"]:
        _job_finish(job, "obsolete", now, error="slack configuration changed")
        return {"done": True, "status": job.status}
    if job.next_attempt is None and job.created + job.data.get("delay", 0) > now:
        job.next_attempt = job.created + job.data["delay"]
        return {"done": True, "status": "deferred"}
    token = outbox.new_claim_token()
    job.claim_token = token
    job.lease_expires_at = now + OUTBOX_LEASE_SECONDS
    job.correlation_id = job.correlation_id or outbox.new_correlation_id()
    job.updated_at = now
    return {"done": False, "id": job.id, "token": token, "now": now}


def recheck_outbox_one(db, claimed):
    job = db.get(Job, claimed["id"], with_for_update=True)
    c = read(db)
    if not job or job.claim_token != claimed["token"]:
        return None
    if not c.get("enabled"):
        job.claim_token = None
        job.lease_expires_at = None
        return None
    if job.installation != c["install"] or job.data["generation"] != c["generation"]:
        _job_finish(job, "obsolete", claimed["now"], error="slack configuration changed")
        return None
    return job


def complete_outbox_one(db, claimed, *, status=None, retry_after=None, error=None, provider_message_id=None):
    job = db.get(Job, claimed["id"], with_for_update=True)
    if not job or job.claim_token != claimed["token"]:
        return None
    if retry_after is not None or (error and status is None):
        return _job_retry(job, claimed["now"], retry_after, error)
    _job_finish(job, status, claimed["now"], error=error, provider_message_id=provider_message_id)
    return job.status


def _session_factory(bind):
    from sqlalchemy.orm import sessionmaker
    return sessionmaker(bind=bind, autocommit=False, autoflush=False)


def process_outbox_due(bind, now=None):
    """Claim, release the session, send, then persist with the claim token."""
    from src.app.tenancy.session import bind_request_session

    sessions = _session_factory(bind)
    with sessions.begin() as db:
        bind_request_session(db)
        claimed = claim_outbox_one(db, now)
    if not claimed:
        return None
    if claimed.get("done"):
        return claimed["status"]
    with sessions.begin() as db:
        bind_request_session(db)
        job = recheck_outbox_one(db, claimed)
        if job is None:
            current = db.get(Job, claimed["id"])
            return current.status if current else None
        config = read(db)
        # Snapshot identifiers only; publish still needs a session for state writes.
        job_id = job.id
    retry_after = None
    error = None
    status = None
    uncertain = False
    try:
        # Recheck already committed. Open a short-lived session for Slack state
        # reads/writes, and keep provider timeouts below the lease.
        with sessions.begin() as db:
            bind_request_session(db)
            job = db.get(Job, job_id, with_for_update=True)
            if not job or job.claim_token != claimed["token"]:
                return None
            config = read(db)
            plan = prepare_publish(db, config, job)
        if isinstance(plan, str):
            status = plan
        else:
            try:
                status = execute_publish(plan)
            except Exception:
                with sessions.begin() as db:
                    bind_request_session(db)
                    job = db.get(Job, job_id, with_for_update=True)
                    if job and job.claim_token == claimed["token"]:
                        apply_publish(db, job, plan, None)
                raise
            with sessions.begin() as db:
                bind_request_session(db)
                job = db.get(Job, job_id, with_for_update=True)
                if job and job.claim_token == claimed["token"]:
                    apply_publish(db, job, plan, status)
    except HTTPException as exc:
        if exc.status_code >= 500 or exc.status_code == 429:
            delay = str((exc.headers or {}).get("Retry-After", ""))
            retry_after = int(delay) if delay.isascii() and delay.isdecimal() and len(delay) <= 9 else OUTBOX_RETRY_SECONDS
            error = "slack temporarily unavailable"
            uncertain = exc.status_code >= 500
        else:
            status = "blocked"
            error = "slack rejected the request"
    except Exception as exc:
        log.error("Slack outbox job %s failed (%s)", job_id, type(exc).__name__)
        retry_after = OUTBOX_RETRY_SECONDS
        error = type(exc).__name__
        uncertain = True
    with sessions.begin() as db:
        bind_request_session(db)
        if retry_after is not None:
            if uncertain:
                error = "provider result uncertain"
            return complete_outbox_one(db, claimed, retry_after=retry_after, error=error)
        return complete_outbox_one(db, claimed, status=status, error=error)


def process_outbox_one(db, now=None):
    """Compatibility entry for tests: run one claimed delivery on this bind."""
    bind = db.get_bind()
    db.commit()
    status = process_outbox_due(bind, now)
    db.expire_all()
    return status


def drain_outbox(stop):
    from src.app.tenancy.context import tenant_context
    from src.app.tenancy.workers import list_active_tenants

    for tenant in list_active_tenants():
        if stop.is_set():
            break
        if tenant.is_demo:
            continue
        try:
            with tenant_context(tenant):
                for _ in range(20):
                    if stop.is_set():
                        break
                    from src.app.database import engine
                    if process_outbox_due(engine) is None:
                        break
        except Exception as exc:
            log.error("Slack outbox tenant %s failed (%s)", tenant.slug, type(exc).__name__)


async def run_outbox(stop):
    while not stop.is_set():
        try:
            await asyncio.to_thread(drain_outbox, stop)
        except Exception as exc:
            log.error("Slack outbox poll failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), OUTBOX_POLL_SECONDS)
        except TimeoutError:
            pass


def share_available(db,run):
    if not os.getenv("FLOCKI_SLACK_KEY"):
        return False
    c=read(db)
    thread=read(db,"thread:"+str(run.id))
    return (c.get("enabled") and "comments" in c["fields"].get(str(run.flow),[])
            and thread.get("install")==c["install"] and thread.get("version")==run.version
            and any(m["channel"].startswith(("C","G")) for m in thread["messages"]))
