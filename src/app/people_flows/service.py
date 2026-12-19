from datetime import timedelta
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


def notification_step(db, user, eid):
    """A delivery grants read-only access while this visit and its audience are current."""
    row = db.execute(select(Person, Step, Flow, Run).select_from(Delivery)
                     .join(Entry, Entry.id == Delivery.entry).join(Run, Run.id == Entry.run)
                     .join(Person, Person.id == Run.person).join(Step, Step.id == Entry.destination)
                     .join(Flow, Flow.id == Run.flow)
                     .where(Delivery.entry == eid, Delivery.recipient == user.id, Delivery.notice.is_not(None),
                            Run.status == "active", Run.step == Entry.destination, Entry.at >= Run.entered,
                            *live)).first()
    if not row:
        return None
    p, step, flow, run = row
    keys = [k for action in step.actions if action["enabled"] for k in action["targets"]]
    if not keys or not db.scalar(recipient_query(db, keys).where(User.id == user.id)):
        return None
    return dict(person=label(p), flow=flow.name, step=step.name,
                instructions=step.instructions, due=due_date(run, step))


def resolve_entry(db, user, eid):
    if visible(db, user):
        row = db.execute(select(Person, Step, Flow).select_from(Entry)
                         .join(Run, Entry.run == Run.id).join(Person, Person.id == Run.person)
                         .join(Step, Entry.destination == Step.id).join(Flow, Flow.id == Run.flow)
                         .where(Entry.id == eid, *live)).first()
        if row:
            p, step, flow = row
            return f"{label(p)} · {flow.name} · {step.name}", f"/people/{p.id}"
    else:
        detail = notification_step(db, user, eid)
        if detail:
            return (f"{detail['person']} · {detail['flow']} · {detail['step']}",
                    f"/notifications/flow-step/{eid}")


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


def recipient_query(db, keys, *, assignment=False):
    if not assignment:
        keys = [key for key in keys if key.startswith(("user:", "group:"))]
    return select(User).where(User.enabled.is_(True), or_(False, *(members(db, key) for key in keys)),
                               or_(User.person_id.is_(None), User.person_id.in_(select(Person.id).where(*live))))


def eligible(db, keys, *, assignment=False):
    return {user.id for user in db.scalars(recipient_query(db, keys, assignment=assignment))
            if not assignment or visible(db, user)}


def named_notification_keys(step):
    return {key for action in step.actions if action["enabled"]
            for key in action["targets"] if key.startswith("user:")}


def notify(db, entry, flow, step, *, slack_recipients=None):
    sent, outcomes = set(), []
    for action in step.actions:
        if not action["enabled"]:
            continue
        users = eligible(db, action["targets"])
        if not flow.options["notify_actor"]:
            users.discard(entry.actor)
        outcomes.append(dict(eligible=len(users), added=len(users - sent)))
        sent.update(users)
    if slack_recipients is not None:
        slack_recipients.update(uid for uid in sent if f"user:{uid}" in named_notification_keys(step))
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
    result["due_days"] = s.due_days
    if manager:
        result["owner"] = s.owner
        result["actions"] = s.actions
    return result


def due_date(run, step):
    # Flow deadlines use South African calendar dates. Entry timestamps are UTC.
    due = run.deadline
    if due is None and step.due_days is not None:
        due = (run.entered + timedelta(hours=2, days=step.due_days)).date()
    return due


def task(db, run, names):
    step = db.get(Step, run.step)
    key = run.assignee or step.owner
    if key and key not in names:
        kind, raw = key.split(":")
        obj = db.get(targets[kind][0], int(raw))
        names[key] = (label(obj) if kind == "user" else obj.name) if obj else "Unavailable"
    due = due_date(run, step)
    return dict(owner_key=key, owner_name=names.get(key), assignee=run.assignee, deadline=str(run.deadline) if run.deadline else None,
                due=str(due) if due else None, overdue=bool(due and due < (now() + timedelta(hours=2)).date()))


def card(db, run, p, identity=True, names=None):
    return dict(**(task(db, run, names if names is not None else {}) if run.status == "active" else {}), id=run.id, person=p.id, name=label(p) if identity else None, step=run.step, flow=run.flow,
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
