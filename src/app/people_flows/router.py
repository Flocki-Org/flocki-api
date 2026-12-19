from fastapi import APIRouter, Depends, Response, Query
from sqlalchemy import select, func, or_
from sqlalchemy.orm import selectinload

from src.app.domain_events import registry as domain_events
from src.app.domain_events.flow_rules import import_actions, notify, step_rules, copy_rules
from src.app.database import get_db
from src.app.sermons.access import get_sermon_actor
from .models import Flow, Step, Run, Entry, Revision, CardComment
from .schemas import Options, Definition, Move, Enrol, Assignment, CommentInput
from .service import (Person, User, check, has, visible, live, person, targets, label, stage,
                      steps, card, transition, eligible, notification_step)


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
    from src.app.domain_events.models import Rule
    from src.app.domain_events.flow_rules import ENTER
    audiences = {}
    for sid, kind in db.execute(select(Rule.step_id, Rule.target_kind).join(Step, Step.id == Rule.step_id)
                                .where(Step.flow == f.id, Rule.event_type == ENTER, Rule.enabled.is_(True))):
        label_kind = "channel" if kind == "channel" else "group" if kind.endswith("group") else "user"
        audiences.setdefault(sid, set()).add(label_kind)
    for item in result["steps"]:
        item["audience"] = sorted(audiences.get(item["id"], ()))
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
                                  available=kind != "role" and bool(eligible(db, [key])),
                                  assignable=bool(eligible(db, [key], assignment=True))))
    return items


def validate_owner(db, actor, key):
    if key:
        kind = key.split(":")[0]
        check(has(db, actor, targets[kind][1]) and eligible(db, [key], assignment=True),
              "Choose an available account, group or role with People Flows access", 422)


@router.get("/people-flow-notices/{eid}")
def notice_detail(eid: int, db=DB, actor=Actor):
    detail = notification_step(db, actor, eid)
    check(detail, "Step unavailable", 404)
    return detail


def assignment_keys(db, actor):
    from src.app.groups.models.database.models import Group, GroupMembership

    keys = [f"user:{actor.id}"]
    if actor.person_id:
        person(db, actor.person_id)
        groups = select(Group.id).join(GroupMembership, Group.id == GroupMembership.group_id).where(
            GroupMembership.person_id == actor.person_id, Group.status == "active", GroupMembership.status == "active")
        keys.extend(f"group:{gid}" for gid in db.scalars(groups))
        from src.app.access.service import effective_roles
        roles = effective_roles()
        role_ids = select(roles.c.role_id).where(roles.c.person_id == actor.person_id)
    else:
        from src.app.access.models import AccountRole
        role_ids = select(AccountRole.role_id).where(AccountRole.user_id == actor.id)
    keys.extend(f"role:{rid}" for rid in db.scalars(role_ids))
    return keys


@router.get("/people-flows/my-tasks")
def my_tasks(db=DB, actor=Actor):
    guard(db, actor)
    keys = assignment_keys(db, actor)
    query = runs().join(Step, Run.step == Step.id).add_columns(Person, Step).where(
        Run.status == "active", func.coalesce(Run.assignee, Step.owner).in_(keys)
    ).options(selectinload(Person.profile_images)).order_by(Run.entered, Run.id)
    names = {}
    cards = [card(db, r, p, names=names) for r, p, step in db.execute(query).all()]
    return sorted(cards, key=lambda c: c["due"] or "9999-12-31")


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
    by_id = {s.id: s for s in old}
    kept = [item.id for item in data.steps if item.id is not None]
    check(len(set(kept)) == len(kept) and set(kept) <= by_id.keys(), "Invalid flow step", 422)
    if not locked:
        for s in old:
            if s.id in kept:
                s.position = -s.position
            else:
                db.refresh(s, with_for_update=True)
                for rule in step_rules(db, s.id):
                    check(has(db, actor, "notifications.manage"), "Cannot remove a step with notification rules", 403)
                    db.delete(rule)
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
        s = by_id[item.id] if item.id else Step(flow=f.id)
        s.position = i + 1
        if item.owner != s.owner:
            validate_owner(db, actor, item.owner)
        if "owner" in item.model_fields_set:
            s.owner = item.owner
        if "due_days" in item.model_fields_set:
            s.due_days = item.due_days
        s.name, s.instructions, s.actions = item.name, item.instructions, []
        db.add(s)
        if item.rules:
            from src.app.domain_events.router import access_for, validate_rule
            from src.app.domain_events.models import Rule
            check(item.id is None and not item.actions, "Edit saved step rules separately", 409)
            db.flush()
            access = access_for(db, actor)
            for draft in item.rules:
                check(draft.step_id is None, "Step is assigned when saving", 422)
                bound = draft.model_copy(update={"step_id": s.id})
                validate_rule(db, access, bound, actor)
                db.add(Rule(**bound.model_dump(), created_by=actor.id))
        if item.actions:
            check(item.id is None, "Edit saved step rules under Notification Rules", 409)
            check(has(db, actor, "notifications.manage"), "Notification permission required", 403)
            db.flush()
            import_actions(db, f, s, [a.model_dump() for a in item.actions], actor.id)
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
            new = Step(flow=copy.id, name=s.name, position=s.position, instructions=s.instructions,
                       actions=[], owner=s.owner, due_days=s.due_days)
            db.add(new)
            db.flush()
            if step_rules(db, s.id):
                check(has(db, actor, "notifications.manage"), "Notification permission required", 403)
                copy_rules(db, s, new)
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
    names = {}
    columns = []
    for s in steps(db, flow):
        if step and s.id != step:
            continue
        query = runs().where(Run.flow == fid, Run.status == "active", Run.step == s.id, matches(q))
        count = db.scalar(query.with_only_columns(func.count(Run.id)))
        rows = db.execute(query.add_columns(Person).options(selectinload(Person.profile_images))
                          .order_by(Run.entered, Run.id).offset(cursor).limit(40))
        columns.append(dict(step=s.id, count=count, cards=[card(db, r, p, names=names) for r, p in rows]))
    return dict(revision=flow.revision, columns=columns)


@router.get("/people/{person_id}/flows")
def profile(person_id: int, cursor: int = Query(0, ge=0), db=DB, actor=Actor):
    guard(db, actor)
    p = person(db, person_id)
    query = select(Run).where(Run.person == p.id).order_by(Run.id.desc())
    return dict(active=[card(db, r, p) for r in db.scalars(query.where(Run.status == "active"))],
                history=[card(db, r, p) for r in db.scalars(query.where(Run.status != "active").offset(cursor).limit(25))])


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
        if data.operation in ("correct_previous", "assign"):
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
    previous_owner = (run.assignee or db.get(Step, run.step).owner) if run else None
    if run:
        if isinstance(data, Assignment):
            check(run.status == "active" and run.version == data.version)
            if data.assignee != run.assignee:
                validate_owner(db, actor, data.assignee)
            run.assignee, run.deadline = data.assignee, data.deadline
            run.version += 1
        else:
            transition(run, [s.id for s in order], f.options, data)
            if previous != run.step:
                run.assignee = run.deadline = None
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
    step = db.get(Step, run.step)
    result = dict(card=card(db, run, p, False))
    from src.app.slack import capture
    capture(db, "task", run.id, version=run.version, revision=f.revision, done=op in ("advance", "complete"))
    owner = run.assignee or step.owner
    kind = {
        "enrol": "people_flow.enrolled",
        "advance": "people_flow.task_advanced",
        "complete": "people_flow.task_completed",
        "assign": "people_flow.task_assigned" if owner != previous_owner else None,
    }.get(op)
    if kind:
        # Completion describes the task we left; advancement and assignment
        # describe the resulting owner. Individual membership isn't an assignment.
        scope_owner = previous_owner if op == "complete" else owner
        owner_kind, _, owner_id = (scope_owner or "").partition(":")
        envelope = domain_events.publish(
            db, kind, entity_id=run.id, actor_id=actor.id,
            scope_id=int(owner_id) if owner_kind == "group" else None,
            scope_role_id=int(owner_id) if owner_kind == "role" else None,
        )
    if kind and envelope is not None and f.state == "published":
        if op in ("advance", "complete"):
            envelope.completed_step_id = previous
        if op in ("enrol", "advance"):
            envelope.entered_step_id = step.id
            result.update(notify(db, envelope, event))
    event.result = result
    db.commit()
    return result


@router.post("/people-flows/{fid}/enrolments")
def enrol(fid: int, data: Enrol, db=DB, actor=Actor):
    return record(db, actor, data, fid=fid)


@router.post("/people-flow-enrolments/{rid}/transitions")
def move(rid: int, data: Move | Assignment, db=DB, actor=Actor):
    return record(db, actor, data, rid=rid)
router.post("/people-flows/{fid}/{operation}")(lifecycle)


def can_comment(db, actor, run):
    if run.status != "active":
        return False
    if has(db, actor, "people_flows.progress"):
        return True
    owner = run.assignee or db.get(Step, run.step).owner
    return bool(owner and owner in assignment_keys(db, actor))


def comment_view(item):
    return dict(id=item.id, author=item.author, body=item.body, step=item.step_name,
                at=item.at.isoformat() + "Z")


@router.get("/people-flow-enrolments/{rid}/comments")
def comments(rid: int, before: int | None = Query(None, gt=0), db=DB, actor=Actor):
    guard(db, actor)
    run = db.scalar(runs().where(Run.id == rid))
    check(run, "Run unavailable", 404)
    query = select(CardComment).where(CardComment.run == rid)
    if before is not None:
        query = query.where(CardComment.id < before)
    rows = db.scalars(query.order_by(CardComment.id.desc()).limit(26)).all()
    from src.app.slack import share_available
    share = share_available(db, run)
    return dict(items=[comment_view(c) for c in rows[:25]], more=len(rows) > 25,
                writable=can_comment(db, actor, run), version=run.version, **({"slack":True} if share else {}))


@router.post("/people-flow-enrolments/{rid}/comments", status_code=201)
def add_comment(rid: int, data: CommentInput, db=DB, actor=Actor):
    guard(db, actor)
    run = db.scalar(runs().where(Run.id == rid).with_for_update(of=Run))
    check(run, "Run unavailable", 404)
    check(run.version == data.version)
    check(can_comment(db, actor, run), "You cannot comment on this task", 403)
    item = CardComment(run=rid, actor=actor.id, author=label(actor), body=data.body,
                       step_name=db.get(Step, run.step).name)
    db.add(item)
    db.flush()
    result = comment_view(item)
    if not db.info.get("slack_inbound") and getattr(data, "share_slack", False):
        from src.app.slack import capture
        capture(db, "comment", run.id, version=run.version, comment=item.id)
    db.commit()
    return result
