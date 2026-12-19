"""Step bindings and restricted People Flow receipts for Notification Rules."""
from sqlalchemy import select
from sqlalchemy.orm import Session

from src.app.domain_events.models import Rule, Delivery
from src.app.domain_events.registry import seed_catalogue
from src.app.people_flows.models import Flow, Step, Delivery as StepReceipt
from src.app.notifications.models import Notice
from src.app.users.models.database.models import User

ENTER = "people_flow.step_entered"
COMPLETE = "people_flow.step_completed"
STEP_EVENTS = (ENTER, COMPLETE)


def import_actions(db, flow, step, actions, author, *, legacy=False):
    """Consume old action input once. A named legacy account also received a Slack DM."""
    destinations = {}
    for action in actions:
        for key in action["targets"]:
            kind, _, value = key.partition(":")
            if kind not in ("user", "group"):
                continue
            kinds = ("group",) if kind == "group" else ("person", "slack_dm") if legacy else ("person",)
            for target in kinds:
                pair = target, value
                destinations[pair] = action.get("enabled", True) or destinations.get(pair, False)
    for (kind, value), enabled in destinations.items():
        db.add(Rule(event_type=ENTER, step_id=step.id, target_kind=kind, target_id=value,
                    created_by=author, enabled=enabled and author is not None,
                    notify_actor=flow.options.get("notify_actor", False)))


def migrate(connection):
    with Session(bind=connection) as db:
        seed_catalogue(db)
        for step, flow in db.execute(select(Step, Flow).join(Flow, Flow.id == Step.flow)):
            if step.actions:
                author = flow.creator if db.get(User, flow.creator) else None
                import_actions(db, flow, step, step.actions, author, legacy=True)
                step.actions = []
        db.flush()


def step_rules(db, step_id):
    return list(db.scalars(select(Rule).where(Rule.step_id == step_id)))


def copy_rules(db, source, destination):
    for rule in step_rules(db, source.id):
        db.add(Rule(step_id=destination.id, **{key: getattr(rule, key) for key in (
            "event_type", "target_kind", "target_id", "template_id", "enabled",
            "notify_actor", "created_by", "scope_id", "scope_role_id")}))


def current_recipient(db, step, uid):
    from .router import may_dispatch_rule, rule_contains_user
    return any(r.event_type == ENTER and r.target_kind in ("person", "group")
               and may_dispatch_rule(db, r) and rule_contains_user(db, r, uid)
               for r in step_rules(db, step.id))


def notify(db, event, entry):
    """Deliver restricted inbox receipts in the write transaction.

    Reserve the same unique delivery keys as asynchronous fan-out. A broader
    enrolment or advancement rule cannot create a second, generic inbox item.
    """
    from .dispatch import matching_rules
    from .router import may_dispatch_rule, recipient_query_for_rule
    db.flush()
    recipients = {}
    rules = list(db.scalars(matching_rules(event).where(
        Rule.event_type == ENTER, Rule.target_kind.in_(("person", "group")))))
    for rule in rules:
        if may_dispatch_rule(db, rule):
            for uid in db.scalars(recipient_query_for_rule(rule)):
                if rule.notify_actor or uid != event.actor_id:
                    recipients.setdefault(uid, rule.id)
    for uid, rule_id in recipients.items():
        notice = Notice(user_id=uid, target_type="flow_entry", target_id=entry.id,
                        kind="flow_entered", section="people_flows")
        db.add(notice)
        db.flush()
        db.add(StepReceipt(entry=entry.id, recipient=uid, notice=notice.id))
        db.add(Delivery(event_id=event.id, rule_id=rule_id, target_kind="person",
                        target_id=str(uid), status="sent"))
    return dict(delivered=len(recipients), warning=bool(rules and not recipients))
