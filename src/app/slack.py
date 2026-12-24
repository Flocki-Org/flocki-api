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
from src.app.slack_rules import compare, current, signed

router = APIRouter(prefix="/integrations/slack", tags=["Slack"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)
BASE_SCOPES = "chat:write,channels:read,groups:read,users:read,groups:history"
EMAIL_SCOPE = "users:read.email"
OUTBOX_POLL_SECONDS = 30
OUTBOX_RETRY_SECONDS = 180
OUTBOX_MAX_ATTEMPTS = 3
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
    __table_args__ = (Index("ix_slack_delivery_due", "status", "next_attempt"),)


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


def profile_links(db, config):
    if not config:
        return []
    result = []
    for row in db.scalars(select(State).where(State.key.like("person-link:%"))):
        link = row.data
        if link.get("install") == config["install"] and link.get("verified"):
            person = db.get(Person, link["person_id"])
            if person:
                result.append(dict(person_id=person.id, person=label(person), member=link["member"]))
    return result


def email_matches(db, c):
    check(c and email_matching(c), "Reconnect Slack to approve email matching", 409)
    users = defaultdict(list)
    members = defaultdict(list)
    for u in db.scalars(select(User).where(
        User.enabled.is_(True), User.password.is_not(None), User.password != "",
        or_(User.person_id.is_(None), User.person_id.in_(select(Person.id).where(*live))),
    )):
        if email := normalized_email(u.email):
            users[email].append(u)
    # Profile-only links confer no login, channel membership or task permissions.
    profiles = defaultdict(list)
    for person in db.scalars(select(Person).where(
        *live, ~Person.id.in_(select(User.person_id).where(User.person_id.is_not(None))),
    )):
        if email := normalized_email(person.email):
            profiles[email].append(person)
    for member in slack_members(db, c):
        email = normalized_email((member.get("profile") or {}).get("email"))
        if email and member.get("id"):
            members[email].append(member)
    existing = [row.data for row in link_states(db)
                if row.data.get("install") == c["install"] and
                (row.data.get("verified") or row.data.get("expires", 0) > time.time())]
    occupied_users = {row.get("uid") for row in existing}
    occupied_members = {row.get("member") for row in existing}
    occupied_people = {row.get("person_id") for row in existing}
    matches = []
    for email in profiles.keys() & members.keys():
        if len(profiles[email]) != 1 or len(members[email]) != 1 or email in users:
            continue
        person, member = profiles[email][0], members[email][0]
        if person.id in occupied_people or member["id"] in occupied_members:
            continue
        proof = hmac.new(setting("KEY").encode(), json.dumps(
            [c["install"], "person", person.id, member["id"], email]).encode(), hashlib.sha256).hexdigest()
        matches.append(dict(person_id=person.id, member=member["id"], person=label(person),
                            slack_name=member.get("real_name") or member.get("name") or member["id"],
                            proof=proof))
    for email in users.keys() & members.keys():
        if len(users[email]) != 1 or len(members[email]) != 1 or email in profiles:
            continue
        user, member = users[email][0], members[email][0]
        if user.id in occupied_users or member["id"] in occupied_members:
            continue
        proof = hmac.new(setting("KEY").encode(), json.dumps(
            [c["install"], user.id, member["id"], email]).encode(), hashlib.sha256).hexdigest()
        matches.append(dict(uid=user.id, member=member["id"], person=label(user),
                            slack_name=member.get("real_name") or member.get("name") or member["id"],
                            proof=proof))
    return sorted(matches, key=lambda m: (m["person"].casefold(), m.get("uid", 0)))


class EmailMatchSelection(BaseModel):
    proofs: list[str] = Field(min_length=1, max_length=50)


@router.get("/email-matches")
def preview_email_matches(db=DB, actor=Actor):
    admin(db, actor)
    return email_matches(db, read(db))


@router.post("/email-matches")
def apply_email_matches(data: EmailMatchSelection, db=DB, actor=Actor):
    admin(db, actor)
    c = read(db, lock=True)
    current = {m["proof"]: m for m in email_matches(db, c)}
    check(len(set(data.proofs)) == len(data.proofs) and all(p in current for p in data.proofs),
          "Matches changed. Reload and review them again.", 409)
    for proof in data.proofs:
        m = current[proof]
        info = dict(member=m["member"], install=c["install"], verified=True,
                    verified_via="email_match", verified_by=actor.id, verified_at=int(time.time()))
        if "person_id" in m:
            from src.app.domain_events.email_limits import digest
            person = db.get(Person, m["person_id"])
            put(db, f"person-link:{person.id}", dict(info, person_id=person.id, email_digest=digest(person.email)))
        else:
            put(db, "link:"+str(m["uid"]), dict(info, uid=m["uid"]))
    db.commit()
    return {"linked": len(data.proofs)}


def links(db, c):
    return {x.data["uid"]:x.data["member"] for x in db.scalars(select(State).where(
        State.key.like("link:%"))) if x.data.get("install")==c["install"] and x.data.get("verified")}


def inspect_channel(db, c, owner, channel, sensitive=True, *, assignment=None):
    info = slack(c,"conversations.info",channel=channel)["channel"]
    unsafe = ("is_archived", "is_shared", "is_ext_shared", "is_org_shared", "is_pending_ext_shared", "is_im", "is_mpim")
    check(info.get("is_member") and not any(info.get(flag) for flag in unsafe)
          and (not sensitive or info.get("is_private")), "Channel unavailable or unsafe", 422)
    actual = set(pages(c,"conversations.members","members",channel=channel))-{c["bot"]}
    return compare(eligible(db,[owner],assignment=sensitive if assignment is None else assignment),links(db,c),actual)


@router.get("")
def status(db=DB, actor=Actor):
    c = read(db)
    me = read(db,"link:"+str(actor.id))
    result = dict(manage=has(db,actor,"integrations.manage"), workspace=c.get("name"),
                  linked=bool(me.get("verified") and me.get("install")==c.get("install")),
                  muted=read(db,"mute:"+str(actor.id)).get("value",False))
    if result["manage"]:
        result.update(email_matching=email_matching(c), enabled=c.get("enabled",False), routes=c.get("routes",[]), fields=c.get("fields",{}),
                      channel_mappings=channel_mappings(c),
                      accounts=links(db,c) if c else {}, profile_links=profile_links(db, c),
                      users={u.id:label(u) for u in db.scalars(select(User).where(User.enabled.is_(True)))},
                      owners={f"group:{x.id}":x.name for x in db.scalars(select(Group))},
                      flows={x.id:x.name for x in db.scalars(select(Flow))},
                      jobs=[dict(id=j.id,kind=j.kind,status=j.status,created=j.created)
                            for j in db.scalars(select(Job).order_by(Job.created.desc()).limit(30))])
    return result


@router.get("/directory")
def directory(db=DB, actor=Actor):
    admin(db,actor)
    c = read(db)
    check(c,"Connect Slack first")
    return dict(channels={x["id"]:x["name"] for x in pages(c,"users.conversations","channels",
        types="public_channel,private_channel",exclude_archived=True) if not x.get("is_shared")},
        members={u["id"]:u.get("real_name") or u["name"] for u in slack_members(db, c)})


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
    return inspect_channel(db, config, data.owner, data.channel, data.trusted_only, assignment=False)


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
        scope = BASE_SCOPES + (","+EMAIL_SCOPE if reconnect else "")
        put(db,"oauth:"+str(uid),dict(state=state,expires=time.time()+600,install=c.get("install")))
        db.commit()
        return "https://slack.com/oauth/v2/authorize?"+urlencode(dict(state=state,
            client_id=setting("CLIENT_ID"),redirect_uri=setting("REDIRECT"),scope=scope))
    if op=="authorize":
        key="oauth:"+str(uid)
        pending=read(db,key,True)
        check(pending.get("expires",0)>time.time() and data.get("state")==pending["state"]
              and c.get("install")==pending.get("install"), "Restart connection")
        try:
            res=requests.post("https://slack.com/api/oauth.v2.access",timeout=8,allow_redirects=False,
                data=dict(client_id=setting("CLIENT_ID"),client_secret=setting("CLIENT_SECRET"),
                          redirect_uri=setting("REDIRECT"),code=data.get("code"))).json()
        except (requests.RequestException, ValueError):
            raise HTTPException(503, "Slack unavailable") from None
        check(res.get("ok") and res.get("team") and res.get("bot_user_id") and res.get("access_token"),
              "Slack authorisation failed",422)
        scopes = [scope.strip() for scope in (res.get("scope") or "").split(",") if scope.strip()]
        if c:
            check(c["team"] == res["team"]["id"] and c["bot"] == res["bot_user_id"],
                  "Choose the Slack workspace already connected to Flocki", 409)
            check((set(BASE_SCOPES.split(",")) | {EMAIL_SCOPE}) <= set(scopes),
                  "Slack did not grant the requested permissions. Existing connection unchanged.", 422)
        token = Fernet(setting("KEY")).encrypt(res["access_token"].encode()).decode()
        put(db,key,{})
        put(db,"config",dict(c or dict(team=res["team"]["id"], name=res["team"]["name"],
            bot=res["bot_user_id"], install=uuid4().hex), token=token, scopes=scopes))
    elif op=="disconnect" and c:
        slack(c,"auth.revoke")
        put(db,"config",{})
    elif op=="test" and c:
        check(data.get("channel") in directory(db,actor)["channels"],"Unavailable channel",422)
        slack(c,"chat.postMessage",channel=data["channel"],text="Flocki test message")
    elif op=="review" and c:
        r=Route.model_validate(data)
        return inspect_channel(db,c,r.owner,r.channel,r.kind=="task" and trusted_only(r.model_dump()))
    elif op == "unlink-profile" and c:
        pid = data.get("person_id")
        check(type(pid) is int and pid > 0, "Choose a linked profile", 422)
        put(db, f"person-link:{pid}", {})
    elif op in ("link","unlink") and c:
        user=int(data["uid"])
        key="link:"+str(user)
        if op=="unlink":
            put(db,key,{})
        else:
            member=data["member"]
            check(member in directory(db,actor)["members"] and db.get(User,user),"Account unavailable")
            check(not any(x.data.get("install")==c["install"] and x.data.get("member")==member and x.key!=key
                          for x in link_states(db)),"Already linked")
            check(not read(db,"mute:"+str(user)).get("value"),"Direct messages disabled",422)
            code=secrets.token_hex(10)
            slack(c,"chat.postMessage",channel=member,text="Enter this code in Flocki Slack settings: "+code)
            put(db,key,dict(uid=user,install=c["install"],member=member,expires=time.time()+600,
                            code=hashlib.sha256(code.encode()).hexdigest()))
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

    slack(c, "chat.postMessage", channel=dest, text="Flocki update",
          blocks=[heading(step.name), section("People Flow notification"),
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
        text=f"Service plan ready · {plan.moved_to_date or plan.original_date}"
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
        res=slack(c,"chat.postMessage",channel=dest,blocks=blocks,text="Flocki update",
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


def process_outbox_one(db, now=None):
    now = int(time.time()) if now is None else now
    c = read(db)
    if not c.get("enabled"):
        return None
    due = func.coalesce(Job.next_attempt, Job.created)
    job = db.scalar(select(Job).where(Job.status.in_(("pending", "queued")), due <= now)
                    .order_by(due, Job.created, Job.id).limit(1)
                    .with_for_update(skip_locked=True))
    if not job:
        return None
    if job.installation != c["install"] or job.data["generation"] != c["generation"]:
        job.status = "obsolete"
        return job.status
    if job.next_attempt is None and job.created + job.data.get("delay", 0) > now:
        job.next_attempt = job.created + job.data["delay"]
        return "deferred"

    retry_after = None
    try:
        with db.begin_nested():
            try:
                job.status = publish(db, c, job)
            except HTTPException as exc:
                if exc.status_code >= 500 or exc.status_code == 429:
                    delay = str((exc.headers or {}).get("Retry-After", ""))
                    retry_after = max(OUTBOX_RETRY_SECONDS, int(delay)) if delay.isascii() and delay.isdecimal() and len(delay) <= 9 else OUTBOX_RETRY_SECONDS
                else:
                    job.status = "blocked"
    except Exception as exc:
        # Do not log payloads, tokens or private Slack content.
        log.error("Slack outbox job %s failed (%s)", job.id, type(exc).__name__)
        retry_after = OUTBOX_RETRY_SECONDS
    if retry_after is not None:
        job.attempts = (job.attempts or 0) + 1
        if job.attempts >= OUTBOX_MAX_ATTEMPTS:
            job.status = "failed"
        else:
            job.status = "pending"
            job.next_attempt = now + retry_after
    return job.status


def drain_outbox(stop):
    from src.app.tenancy.context import tenant_context
    from src.app.tenancy.session import bind_request_session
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
                    with SessionLocal.begin() as db:
                        bind_request_session(db)
                        if process_outbox_one(db) is None:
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
