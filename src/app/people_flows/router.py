from fastapi import APIRouter, Depends, Response, Query
from sqlalchemy import select, func, or_
from sqlalchemy.orm import selectinload

from src.app.database import get_db
from src.app.sermons.access import get_sermon_actor
from .models import Flow, Step, Run, Entry, Revision
from .schemas import Options, Definition, Move, Enrol
from .service import (Person, User, check, has, visible, live, person, targets, label, stage,
                      steps, card, transition, notify, eligible)


def private(response: Response):
    response.headers["Cache-Control"] = "private, no-store"


router = APIRouter(tags=["People Flows"], dependencies=[Depends(private)])
DB = Depends(get_db)
Actor = Depends(get_sermon_actor)


def guard(db, actor, grant="view"):
    allowed = visible(db, actor) if grant == "view" else has(db, actor, "people_flows."+grant)
    check(allowed, "People Flow permission required", 403)


def find(db, fid, lock=False):
    q = select(Flow).where(Flow.id == fid)
    flow = db.scalar(q.with_for_update() if lock else q)
    check(flow, "Flow unavailable", 404)
    return flow


def runs():
    return select(Run).join(Person, Run.person == Person.id).where(*live)


def describe(db, f, actor, audit=False):
    manager = audit or has(db, actor, "people_flows.manage")
    check(manager or (visible(db, actor) and f.state != "draft"), "Flow unavailable", 404)
    result = dict(id=f.id, name=f.name, description=f.description, state=f.state, revision=f.revision,
                  options=f.options, steps=[stage(s, manager) for s in steps(db, f)])
    if not audit and visible(db, actor):
        result["count"] = db.scalar(runs().where(Run.flow == f.id, Run.status == "active").with_only_columns(func.count(Run.id)))
    if manager:
        result["locked"] = db.scalar(select(Run.id).where(Run.flow == f.id).limit(1)) is not None
    return result


@router.get("/people-flows")
def listing(db=DB, actor=Actor):
    q = select(Flow).order_by(Flow.name)
    if not has(db, actor, "people_flows.manage"):
        guard(db, actor)
        q = q.where(Flow.state != "draft")
    return [describe(db, f, actor) for f in db.scalars(q)]


@router.get("/people-flows/settings")
def defaults(db=DB, actor=Actor):
    guard(db, actor, "manage")
    return db.scalar(select(Revision.snapshot).where(Revision.flow.is_(None)).order_by(Revision.id.desc()).limit(1)) or Options().model_dump()


@router.put("/people-flows/settings")
def settings(data: Options, db=DB, actor=Actor):
    guard(db, actor, "manage")
    db.add(Revision(actor=actor.id, snapshot=data.model_dump()))
    db.commit()
    return data


@router.get("/people-flows/targets")
def directory(db=DB, actor=Actor):
    guard(db, actor, "manage")
    items = []
    for kind, (model, permission) in targets.items():
        if has(db, actor, permission):
            for obj in db.scalars(select(model)):
                key = f"{kind}:{obj.id}"
                items.append(dict(key=key, name=label(obj) if model is User else obj.name,
                                  available=bool(eligible(db, [key]))))
    return items


@router.get("/people-flows/candidates")
def candidates(q: str = Query(min_length=1), db=DB, actor=Actor):
    guard(db, actor)
    guard(db, actor, "progress")
    return [dict(id=p.id, name=label(p)) for p in db.scalars(select(Person).where(*live, matches(q)).order_by(Person.id).limit(30))]


@router.get("/people-flows/{fid}")
def detail(fid: int, db=DB, actor=Actor):
    return describe(db, find(db, fid), actor)


def save(db, actor, f):
    db.flush()
    db.add(Revision(flow=f.id, actor=actor.id, snapshot=describe(db, f, actor, True)))
    result = describe(db, f, actor)
    db.commit()
    return result


@router.post("/people-flows")
@router.put("/people-flows/{fid}")
def edit(data: Definition, fid: int | None = None, db=DB, actor=Actor):
    guard(db, actor, "manage")
    f = find(db, fid, True) if fid else Flow(creator=actor.id, revision=0)
    check(f.revision == data.revision and f.state != "archived")
    old = steps(db, f) if fid else []
    locked = fid and db.scalar(select(Run.id).where(Run.flow == fid).limit(1))
    if locked:
        check([(s.id, s.name) for s in old] == [(s.id, s.name) for s in data.steps]
              and f.options["flexible"] == data.options.flexible, "Duplicate this flow to change its structure")
    else:
        for s in old:
            db.delete(s)
        db.flush()
    f.name, f.description, f.options = data.name, data.description, data.options.model_dump()
    f.revision += 1
    db.add(f)
    db.flush()
    for i, item in enumerate(data.steps):
        for action in item.actions:
            for key in action.targets:
                kind, raw = key.split(":")
                model, permission = targets[kind]
                check(has(db, actor, permission) and db.get(model, int(raw)), "Recipient unavailable", 422)
        s = old[i] if locked else Step(flow=f.id, position=i+1)
        s.name, s.instructions, s.actions = item.name, item.instructions, [a.model_dump() for a in item.actions]
        db.add(s)
    return save(db, actor, f)


def lifecycle(fid: int, operation: str, revision: int, db=DB, actor=Actor):
    guard(db, actor, "manage")
    f = find(db, fid, True)
    check(f.revision == revision)
    if operation == "duplicate":
        copy = Flow(name=(f.name[:110]+" (copy)"), creator=actor.id, description=f.description, options=f.options)
        db.add(copy)
        db.flush()
        for s in steps(db, f):
            db.add(Step(flow=copy.id, name=s.name, position=s.position, instructions=s.instructions, actions=s.actions))
        return save(db, actor, copy)
    check((operation == "publish" and f.state == "draft" and steps(db, f)) or
          (operation == "archive" and f.state != "archived"))
    f.state = "published" if operation == "publish" else "archived"
    f.revision += 1
    return save(db, actor, f)


def matches(q):
    return or_(*((func.coalesce(first, "") + " " + func.coalesce(Person.last_name, "")).ilike(f"%{q}%")
                 for first in (Person.first_name, Person.preferred_name)))


@router.get("/people-flows/{fid}/board")
def board(fid: int, q: str = "", step: int | None = None, cursor: int = Query(0, ge=0), db=DB, actor=Actor):
    guard(db, actor)
    flow = find(db, fid)
    check(flow.state != "draft", "Flow unavailable", 404)
    columns = []
    for s in steps(db, flow):
        if step and s.id != step:
            continue
        query = runs().where(Run.flow == fid, Run.status == "active", Run.step == s.id, matches(q))
        count = db.scalar(query.with_only_columns(func.count(Run.id)))
        rows = db.execute(query.add_columns(Person).options(selectinload(Person.profile_images))
                          .order_by(Run.entered, Run.id).offset(cursor).limit(40))
        columns.append(dict(step=s.id, count=count, cards=[card(r, p) for r, p in rows]))
    return dict(revision=flow.revision, columns=columns)


@router.get("/people/{person_id}/flows")
def profile(person_id: int, cursor: int = Query(0, ge=0), db=DB, actor=Actor):
    guard(db, actor)
    p = person(db, person_id)
    query = select(Run).where(Run.person == p.id).order_by(Run.id.desc())
    return dict(active=[card(r, p) for r in db.scalars(query.where(Run.status == "active"))],
                history=[card(r, p) for r in db.scalars(query.where(Run.status != "active").offset(cursor).limit(25))])


@router.get("/people-flow-enrolments/{rid}/history")
def history(rid: int, db=DB, actor=Actor):
    guard(db, actor)
    check(db.scalar(runs().where(Run.id == rid)), "Run unavailable", 404)
    return [dict(operation=e.operation, previous=e.previous, step=e.destination, at=e.at.isoformat()+"Z",
                 reason=e.request.get("reason") if has(db, actor, "people_flows.manage") else None)
            for e in db.scalars(select(Entry).where(Entry.run == rid).order_by(Entry.id))]


def record(db, actor, data, fid=None, rid=None):
    guard(db, actor)
    guard(db, actor, "progress")
    if rid is not None:
        if data.operation == "correct_previous":
            guard(db, actor, "manage")
        fid = db.scalar(runs().with_only_columns(Run.flow).where(Run.id == rid))
        check(fid, "Run unavailable", 404)
    f = find(db, fid, True)
    run = db.scalar(select(Run).where(Run.id == rid).with_for_update()) if rid is not None else None
    p = person(db, run.person if run else data.person, True)
    request = dict(data.model_dump(mode="json"), flow=fid, run=rid)
    prior = db.scalar(select(Entry).where(Entry.actor == actor.id, Entry.command == str(data.command)))
    if prior:
        check(prior.request == request, "Command already used")
        return prior.result
    check(f.revision == data.revision)
    order = steps(db, f)
    previous = run.step if run else None
    if run:
        transition(run, [s.id for s in order], f.options, data)
    else:
        check(f.state == "published", "Flow is closed")
        prior_runs = select(Run.id).where(Run.flow == fid, Run.person == p.id)
        if f.options["repeat"]:
            prior_runs = prior_runs.where(Run.status == "active")
        check(not db.scalar(prior_runs.limit(1)), "Already enrolled or repeat disabled")
        run = Run(flow=fid, person=p.id, step=order[0].id)
        db.add(run)
    db.flush()
    op = data.operation if rid is not None else "enrol"
    event = Entry(run=run.id, actor=actor.id, command=str(data.command), request=request,
                  operation=op, previous=previous, destination=run.step, result={})
    db.add(event)
    db.flush()
    outcome = notify(db, event, f, db.get(Step, run.step)) if op in ("enrol", "advance") else {}
    result = dict(card=card(run, p, False), **outcome)
    event.result = result
    db.commit()
    return result


@router.post("/people-flows/{fid}/enrolments")
def enrol(fid: int, data: Enrol, db=DB, actor=Actor):
    return record(db, actor, data, fid=fid)


@router.post("/people-flow-enrolments/{rid}/transitions")
def move(rid: int, data: Move, db=DB, actor=Actor):
    return record(db, actor, data, rid=rid)
router.post("/people-flows/{fid}/{operation}")(lifecycle)
