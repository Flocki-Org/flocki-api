"""Single church per configured schema. No ambient tenant selection."""
import hashlib
import hmac
import json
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
from sqlalchemy import Column, Integer, String, JSON, select, event, or_

from src.app.database import Base, SessionLocal, get_db
from src.app.sermons.access import get_sermon_actor
from src.app.people_flows.service import (User, Role, Group, Flow, Run, Step, Person, has,
                                         eligible, label, check, visible, live)
from src.app.events.models.database.models import EventOccurrence
from src.app.slack_rules import compare, current, signed

router = APIRouter(prefix="/integrations/slack", tags=["Slack"])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)
BASE_SCOPES = "chat:write,channels:read,groups:read,users:read,groups:history"
EMAIL_SCOPE = "users:read.email"


class State(Base):
    __tablename__ = "slack_state"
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


def read(db, key="config", lock=False):
    row = db.get(State, key, with_for_update=lock)
    return row.data if row else {}


def put(db, key, data):
    db.merge(State(key=key, data=data))
    db.flush()


def admin(db, actor):
    check(has(db, actor, "integrations.manage"), "Integration permission required", 403)


def setting(name):
    value = os.getenv("FLOCKI_SLACK_"+name)
    check(value, "Slack is not configured on this server", 503)
    return value


def slack(c, method, **payload):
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
    for member in slack_members(db, c):
        email = normalized_email((member.get("profile") or {}).get("email"))
        if email and member.get("id"):
            members[email].append(member)
    existing = [row.data for row in db.scalars(select(State).where(State.key.like("link:%")))
                if row.data.get("install") == c["install"] and
                (row.data.get("verified") or row.data.get("expires", 0) > time.time())]
    occupied_users = {row.get("uid") for row in existing}
    occupied_members = {row.get("member") for row in existing}
    matches = []
    for email in users.keys() & members.keys():
        if len(users[email]) != 1 or len(members[email]) != 1:
            continue
        user, member = users[email][0], members[email][0]
        if user.id in occupied_users or member["id"] in occupied_members:
            continue
        proof = hmac.new(setting("KEY").encode(), json.dumps(
            [c["install"], user.id, member["id"], email]).encode(), hashlib.sha256).hexdigest()
        matches.append(dict(uid=user.id, member=member["id"], person=label(user),
                            slack_name=member.get("real_name") or member.get("name") or member["id"],
                            proof=proof))
    return sorted(matches, key=lambda m: (m["person"].casefold(), m["uid"]))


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
        put(db, "link:"+str(m["uid"]), dict(uid=m["uid"], member=m["member"], install=c["install"],
            verified=True, verified_via="email_match", verified_by=actor.id, verified_at=int(time.time())))
    db.commit()
    return {"linked": len(data.proofs)}


def links(db, c):
    return {x.data["uid"]:x.data["member"] for x in db.scalars(select(State).where(
        State.key.like("link:%"))) if x.data.get("install")==c["install"] and x.data.get("verified")}


def inspect_channel(db, c, owner, channel, sensitive=True):
    info = slack(c,"conversations.info",channel=channel)["channel"]
    check(info.get("is_member") and not info.get("is_archived") and not info.get("is_shared")
          and (not sensitive or info.get("is_private")), "Channel unavailable or unsafe", 422)
    actual = set(pages(c,"conversations.members","members",channel=channel))-{c["bot"]}
    return compare(eligible(db,[owner],assignment=sensitive),links(db,c),actual)


@router.get("")
def status(db=DB, actor=Actor):
    c = read(db)
    me = read(db,"link:"+str(actor.id))
    result = dict(manage=has(db,actor,"integrations.manage"), workspace=c.get("name"),
                  linked=bool(me.get("verified") and me.get("install")==c.get("install")),
                  muted=read(db,"mute:"+str(actor.id)).get("value",False))
    if result["manage"]:
        result.update(email_matching=email_matching(c), enabled=c.get("enabled",False), routes=c.get("routes",[]), fields=c.get("fields",{}),
                      accounts=links(db,c) if c else {},
                      users={u.id:label(u) for u in db.scalars(select(User).where(User.enabled.is_(True)))},
                      owners={f"{kind}:{x.id}":kind+" · "+x.name for kind,model in
                              [("role",Role),("group",Group)] for x in db.scalars(select(model))},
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
    owner: str = Field(pattern=r"^(group|role):[1-9][0-9]*$")
    kind: str = Field(pattern="^(plan|task)$")
    channel: str = Field("",pattern="^([CG][A-Z0-9]+)?$")
    recipients: list[int] = Field(default_factory=list)
    private: bool = False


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
        for key in ("PRODUCER_KEY","CONSUMER_KEY"):
            check(len(setting(key))>=32,"Slack signing keys are missing",503)
        check(setting("WEB_ORIGIN").startswith("https://"),"Set HTTPS web origin",503)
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
        return inspect_channel(db,c,r.owner,r.channel,r.kind=="task")
    elif op in ("link","unlink") and c:
        user=int(data["uid"])
        key="link:"+str(user)
        if op=="unlink":
            put(db,key,{})
        else:
            member=data["member"]
            check(member in directory(db,actor)["members"] and db.get(User,user),"Account unavailable")
            check(not any(x.data.get("install")==c["install"] and x.data.get("member")==member and x.key!=key
                          for x in db.scalars(select(State).where(State.key.like("link:%")))),"Already linked")
            check(not read(db,"mute:"+str(user)).get("value"),"Direct messages disabled",422)
            code=secrets.token_hex(10)
            slack(c,"chat.postMessage",channel=member,text="Enter this code in Flocki Slack settings: "+code)
            put(db,key,dict(uid=user,install=c["install"],member=member,expires=time.time()+600,
                            code=hashlib.sha256(code.encode()).hexdigest()))
    elif op=="retry" and c:
        row=db.get(Job,data["id"],with_for_update=True)
        check(row and row.status in ("pending","blocked") and row.installation==c["install"],"Cannot retry")
        row.status="pending"
        schedule(db,row.id)
    else:
        raise HTTPException(404)
    db.commit()


def sign_job(job_id, delay):
    body=json.dumps(dict(id=job_id,delay=delay)).encode()
    stamp=str(int(time.time()))
    key=setting("PRODUCER_KEY").encode()
    mac=hmac.new(key,stamp.encode()+b":"+body,hashlib.sha256).hexdigest()
    return body,{"x-time":stamp,"x-mac":mac}


def enqueue(job_id,delay):
    try:
        body,headers=sign_job(job_id,delay)
        r=requests.post("https://slack.flocki.cloud/flocki-slack/v1/enqueue",data=body,headers=headers,
                        timeout=4,allow_redirects=False)
        if r.status_code==200:
            with SessionLocal.begin() as db:
                db.query(Job).filter_by(id=job_id,status="pending").update({"status":"queued"})
    except Exception:
        import logging
        logging.getLogger(__name__).warning("Slack handoff pending %s",job_id)


def schedule(db,job_id,delay=0):
    db.info.setdefault("slack_jobs",[]).append((job_id,delay))


@event.listens_for(SessionLocal,"after_commit")
def handoff(db):
    if not db.in_nested_transaction():
        for job_id,delay in db.info.pop("slack_jobs",[]):
            enqueue(job_id,delay)


@event.listens_for(SessionLocal,"after_rollback")
def rollback(db):
    db.info.pop("slack_jobs",None)


def capture(db,kind,target,delay=0,**data):
    if not os.getenv("FLOCKI_SLACK_KEY"):
        return
    c=read(db)
    if not c.get("enabled"):
        return
    job_id=uuid4().hex
    if kind=="plan":
        put(db,"latest:"+str(target),{"id":job_id})
    db.add(Job(id=job_id,installation=c["install"],kind=kind,target=target,created=int(time.time()),
               status="pending",data=dict(**data,generation=c["generation"],delay=delay)))
    schedule(db,job_id,delay)


def audience(db,c,kind,owner):
    mapping=links(db,c)
    allowed=eligible(db,[owner],assignment=kind=="task")
    if owner.startswith("user:"):
        recipients=allowed
    else:
        route=next((r for r in c["routes"] if r["owner"]==owner and r["kind"]==kind),None)
        if not route:
            return []
        if not route["private"]:
            channel=route["channel"]
            diff=inspect_channel(db,c,owner,channel,kind=="task")
            # Slack may reach a subset of eligible people. Never post personal data to outsiders.
            check(kind!="task" or (allowed and not diff["extra"]),"Membership mismatch",422)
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
    from src.app.people_flows.service import named_notification_keys, notification_step

    data = j.data
    flow = db.get(Flow, run.flow)
    if run.status != "active" or not flow or flow.revision != data["revision"]:
        return "obsolete"
    uid = data["recipient"]
    key = f"user:{uid}"
    if (key not in named_notification_keys(step) or uid not in eligible(db, [key])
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
    origin=setting("WEB_ORIGIN").rstrip("/")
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
    channels=audience(db,c,"plan" if j.kind=="plan" else "task",owner)
    if not channels:
        return "blocked"
    if j.kind=="comment":
        from src.app.people_flows.models import CardComment
        item=db.get(CardComment,data["comment"])
        if not share_available(db,run) or not item or "comments" not in fields or prior.get("version")!=run.version or prior.get("install")!=c["install"]:
            return "obsolete"
        if prior.get("job") and db.get(Job,prior["job"]).data["generation"]!=c["generation"]:
            return "obsolete"
        for msg in prior["messages"]:
            if msg["channel"] in channels:
                slack(c,"chat.postMessage",channel=msg["channel"],thread_ts=msg["ts"],
                      text=item.body,mrkdwn=False,parse="none",unfurl_links=False,unfurl_media=False)
        return "sent"
    messages=[]
    for dest in channels:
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
        messages.append(dict(channel=res["channel"],ts=res["ts"]))
        if j.kind=="plan":
            put(db,sent_key,{"digest":data["digest"]})
    if j.kind=="task":
        put(db,thread_key,dict(install=c["install"],version=run.version,messages=messages,job=j.id))
        for m in messages:
            put(db,"msg:"+m["channel"]+":"+m["ts"],{"run":run.id})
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
        db.add(State(key=key,data={"source":"slack"}))
        db.info["slack_inbound"]=True
        flows.add_comment(rid,CommentInput(version=run.version,body=data["text"]),db,actor)


@router.post("/deliver")
async def deliver(request:Request,db=DB):
    from starlette.concurrency import run_in_threadpool
    body=await request.body()
    check(signed(setting("CONSUMER_KEY"),request.headers.get("x-time",""),body,
                 request.headers.get("x-mac",""),time.time()),"Invalid signature",401)
    return await run_in_threadpool(process,db,json.loads(body))


def process(db,data):
    c=read(db)
    if not c.get("enabled"):
        return {"status":"paused"}
    j=None
    try:
        if "id" not in data:
            interact(db,c,data)
            return {"status":"processed"}
        j=db.get(Job,data["id"],with_for_update=True)
        if not j or j.status not in ("pending","queued"):
            return {"status":"ignored"}
        if j.installation!=c["install"] or j.data["generation"]!=c["generation"]:
            j.status="obsolete"
        elif j.created+j.data["delay"]>time.time():
            raise HTTPException(503,"Not due",headers={"Retry-After":str(j.created+j.data["delay"]-int(time.time()))})
        else:
            j.status=publish(db,c,j)
    except HTTPException as exc:
        if exc.status_code>=500 or exc.status_code==429:
            raise
        if not j:
            db.rollback()
            return {"status":"denied"}
        j.status="blocked"
    status=j.status
    db.commit()
    return {"status":status}


def share_available(db,run):
    if not os.getenv("FLOCKI_SLACK_KEY"):
        return False
    c=read(db)
    thread=read(db,"thread:"+str(run.id))
    return (c.get("enabled") and "comments" in c["fields"].get(str(run.flow),[])
            and thread.get("install")==c["install"] and thread.get("version")==run.version
            and any(m["channel"].startswith(("C","G")) for m in thread["messages"]))
