from fastapi import HTTPException
from sqlalchemy import or_, select, func
from src.app.access.models import AccountRole, Role
from src.app.access.service import scopes_for, effective_roles
from src.app.groups.models.database.models import Group, GroupMembership
from src.app.notifications.models import Notice, now
from src.app.people.models.database.models import Person
from src.app.users.models.database.models import User
from .models import Flow, Step, Run, Entry, Delivery


def check(value, message="Progress changed. Refresh and try again.", code=409):
    if not value:
        raise HTTPException(code, message)


def has(db, user, key):
    return user.enabled and "global" in scopes_for(db, user.person_id, key, user_id=user.id)


def visible(db, user):
    return has(db, user, "people_flows.view") and has(db, user, "people.view")


live = (Person.archived_at.is_(None), func.coalesce(Person.lifecycle_status, "") != "archived")


def person(db, pid, lock=False):
    q = select(Person).where(Person.id == pid, *live)
    row = db.scalar(q.with_for_update() if lock else q)
    check(row, "Person unavailable", 404)
    return row


def label(p):
    return " ".join(filter(None, [getattr(p, "preferred_name", None) or p.first_name, p.last_name])) or f"#{p.id}"


def resolve_entry(db, user, eid):
    if visible(db, user):
        row = db.execute(select(Person, Step, Flow).select_from(Entry)
                         .join(Run, Entry.run == Run.id).join(Person, Person.id == Run.person)
                         .join(Step, Entry.destination == Step.id).join(Flow, Flow.id == Run.flow)
                         .where(Entry.id == eid, *live)).first()
        if row:
            p, step, flow = row
            return f"{label(p)} · {flow.name} · {step.name}", f"/people/{p.id}"


targets = {"user": (User, "users.view"), "role": (Role, "roles.view"), "group": (Group, "groups.view")}


def members(db, key):
    kind, raw = key.split(":")
    pk = int(raw)
    if kind == "user":
        return User.id == pk
    if kind == "role":
        roles = effective_roles()
        return or_(User.person_id.in_(select(roles.c.person_id).where(roles.c.role_id == pk)),
                   User.person_id.is_(None) & User.id.in_(select(AccountRole.user_id).where(AccountRole.role_id == pk)))
    return User.person_id.in_(select(GroupMembership.person_id).join(Group, Group.id == GroupMembership.group_id)
                              .where(Group.id == pk, Group.status == "active", GroupMembership.status == "active"))


def eligible(db, keys):
    query = select(User).where(User.enabled.is_(True), or_(*(members(db, key) for key in keys)),
                               or_(User.person_id.is_(None), User.person_id.in_(select(Person.id).where(*live))))
    return {user.id for user in db.scalars(query) if visible(db, user)}


def notify(db, entry, flow, step):
    sent, outcomes = set(), []
    for action in step.actions:
        if not action["enabled"]:
            continue
        users = eligible(db, action["targets"])
        if not flow.options["notify_actor"]:
            users.discard(entry.actor)
        outcomes.append(dict(eligible=len(users), added=len(users - sent)))
        sent.update(users)
    for uid in sent:
        notice = Notice(user_id=uid, target_type="flow_entry", target_id=entry.id,
                        kind="flow_entered", section="people_flows")
        db.add(notice)
        db.flush()
        db.add(Delivery(entry=entry.id, recipient=uid, notice=notice.id))
    return dict(delivered=len(sent), warning=bool(outcomes and not sent), outcomes=outcomes)


def steps(db, flow):
    return list(db.scalars(select(Step).where(Step.flow == flow.id).order_by(Step.position)))


def stage(s, manager=False):
    audience = sorted({key.split(":")[0] for a in s.actions if a["enabled"] for key in a["targets"]})
    result = dict(id=s.id, name=s.name, instructions=s.instructions, audience=audience)
    if manager:
        result["actions"] = s.actions
    return result


def card(run, p, identity=True):
    return dict(id=run.id, person=p.id, name=label(p) if identity else None, step=run.step, flow=run.flow,
                image=p.profile_images[0].image_id if identity and p.profile_images else None,
                version=run.version, status=run.status, credits=run.credits,
                entered=run.entered.isoformat()+"Z", ended=run.ended.isoformat()+"Z" if run.ended else None)


def transition(run, order, options, move):
    check(run.status == "active" and run.version == move.version)
    remaining = [i for i in order if i not in run.credits]
    op = move.operation
    if op == "withdraw":
        run.status = "withdrawn"
    elif op == "correct_previous":
        check(options["corrections"] and move.reason.strip() and run.credits, "A previous step and reason are required")
        run.credits = run.credits[:-1]
    elif op == "credit":
        check(options["flexible"] and move.credit in remaining[1:], "Choose a later outstanding step")
        run.credits = [*run.credits, move.credit]
    else:
        check(op == ("complete" if len(remaining) == 1 else "advance"), "Invalid destination")
        run.credits = [*run.credits, run.step]
        if op == "complete":
            run.status = "completed"
    if run.status != "active":
        run.ended = now()
    else:
        dest = next(i for i in order if i not in run.credits)
        if dest != run.step:
            run.step, run.entered = dest, now()
    run.version += 1
