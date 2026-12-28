"""Only explicit catalogue fields can be interpolated. Never evaluate template code."""
import re
from html import escape

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.app.i18n import tr, date_label
from src.app.domain_events.email_transport import EmailBlocked, Message, address
from src.app.domain_events.registry import CATALOG

TOKEN = re.compile(r"\{\{\s*([a-zA-Z][a-zA-Z0-9_.]*)\s*\}\}")
COMMON = ("recipient.firstName", "recipient.name", "recipient.email", "event.label", "event.date", "event.details")
FIELDS = {
    "sermon": ("sermon.title", "sermon.passage", "sermon.preacher"),
    "person": ("person.name",),
    "series": ("calendar.summary",),
    "occurrence": ("service.summary",),
    None: ("flow.name",),
    "ministry_task": ("task.title", "ministry.name", "column.name"),
}


def available(key):
    return COMMON + FIELDS[CATALOG[key].target_type]


def references(row):
    return sorted({key for field in (row.subject, row.heading, row.body, row.footer, row.button)
                   for key in TOKEN.findall(field)})


def incompatible(row, key):
    return sorted(set(references(row)) - set(available(key)))


class TemplateInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, from_attributes=True)
    name: str = Field(min_length=1, max_length=80)
    subject: str = Field(min_length=1, max_length=180)
    heading: str = Field(min_length=1, max_length=160)
    body: str = Field(min_length=1, max_length=6000)
    footer: str = Field(default="", max_length=300)
    button: str = Field(default="Open in Flocki", min_length=1, max_length=60)
    accent: str = Field(default="#075985", pattern=r"^#[0-9a-fA-F]{6}$")

    @model_validator(mode="after")
    def validate_tokens(self):
        if any("\x00" in value for value in self.model_dump().values()):
            raise ValueError("Invalid character")
        for value in (self.subject, self.heading, self.body, self.footer, self.button):
            if re.search(r"[{}]", TOKEN.sub("", value)):
                raise ValueError("Use double braces around each variable")
        if set(references(self)) - {name for key in CATALOG for name in available(key)}:
            raise ValueError("Unknown email variable")
        return self


def person_name(person):
    return " ".join(filter(None, (person.preferred_name or person.first_name, person.last_name))) or "Member"


def context(db, user, event, detail, recipient):
    from src.app.people.models.database.models import Person
    from src.app.people_flows.models import Flow, Run
    from src.app.sermons.models import Sermon

    person = db.get(Person, user.person_id) if user.person_id else None
    first = (person and (person.preferred_name or person.first_name)) or user.first_name or "there"
    last = (person and person.last_name) or user.last_name
    values = {
        "recipient.name": " ".join(filter(None, (first, last))),
        "recipient.firstName": first, "recipient.email": recipient,
        "event.label": tr(CATALOG[event.event_type].label),
        "event.date": date_label(event.created_at, "%d %b %Y", "medium"),
    }
    kind = CATALOG[event.event_type].target_type
    if kind == "sermon":
        sermon = db.get(Sermon, event.entity_id)
        from src.app.domain_events.content import name
        values.update({"sermon.title": sermon.title or "Untitled sermon", "sermon.passage": sermon.passage or "—",
                       "sermon.preacher": name(db, sermon.preacher_id, sermon.preacher_name) or "—"})
    elif kind == "person":
        values["person.name"] = person_name(db.get(Person, event.entity_id))
    elif kind is None:
        run = db.get(Run, event.entity_id)
        values["flow.name"] = db.get(Flow, run.flow).name
    elif kind == "ministry_task":
        from src.app.departments.models.database.models import Department
        from src.app.ministry_tasks.models import TaskCard, TaskColumn
        card = db.get(TaskCard, event.entity_id)
        column_id = event.entered_column_id or event.left_column_id or (card.column_id if card else None)
        column = db.get(TaskColumn, column_id) if column_id else None
        ministry = db.get(Department, card.ministry_id) if card else None
        values.update({
            "task.title": card.title if card else values["event.label"],
            "ministry.name": ministry.name if ministry else "Ministry",
            "column.name": column.name if column else "Column",
        })
    else:
        values[FIELDS[kind][0]] = detail[0] or values["event.label"]
    return values


def render(template, values, recipient, link, *, activity_details=""):
    def fill(value):
        return TOKEN.sub(lambda match: values[match.group(1)], value)

    subject = " ".join(fill(template.subject).split())[:250]
    heading, body, footer, button = map(fill, (template.heading, template.body, template.footer, template.button))
    existing = "\n".join((subject, heading, body, footer))
    missing = [line for line in activity_details.splitlines() if line and line not in existing]
    if missing:
        body += "\n\n## " + tr("Activity details") + "\n" + "\n".join(missing)
    if not subject or sum(map(len, (heading, body, footer, button))) > 30000:
        raise EmailBlocked()
    text = f"{heading}\n\n{body}\n\n{button}: {link}\n\n{footer}".strip()
    accent = template.accent
    parts = []
    for line in body.split("\n"):
        if line == "---":
            parts.append('<hr style="border:0;border-top:1px solid #cbd5e1">')
        elif line.startswith("## "):
            parts.append("<h2>" + escape(line[3:]) + "</h2>")
        elif line.startswith("> "):
            parts.append('<div style="padding:12px;background:#f1f5f9">' + escape(line[2:]) + '</div>')
        else:
            parts.append(escape(line) + "<br>")
    html = f"""<!doctype html><html><body style="margin:0;background:#f1f5f9;padding:24px 12px">
    <div style="margin:auto;max-width:540px;background:white;border-radius:12px;border-top:6px solid {accent};
                padding:28px;color:#1e293b;font:16px/1.6 Arial,sans-serif;overflow-wrap:anywhere">
      <h1 style="font-size:24px;line-height:1.25;margin:0 0 18px">{escape(heading)}</h1>
      <div>{''.join(parts)}</div>
      <p style="margin:26px 0"><a style="display:inline-block;background:{accent};color:white;text-decoration:none;
          padding:12px 20px;border-radius:6px;font-weight:bold" href="{escape(link)}">{escape(button)}</a></p>
      <div style="color:#64748b;font-size:13px;border-top:1px solid #e2e8f0;padding-top:16px">{escape(footer)}</div>
    </div></body></html>"""
    return Message(recipient, subject, text, html)


def prepare(db, rule, event, job, link):
    from src.app.domain_events.dispatch import resolve_for_recipient
    from src.app.domain_events.models import EmailTemplate, EmailVersion
    from src.app.notifications.models import Subscription
    from sqlalchemy import select
    from src.app.users.models.database.models import User

    user = db.get(User, int(job.target_id))
    if not user or not db.get(Subscription, (user.id, "email")):
        raise EmailBlocked()
    recipient = address(user.email) if user else None
    template = db.get(EmailTemplate, rule.template_id) if rule.template_id else None
    if not recipient or not template or incompatible(template, event.event_type):
        raise EmailBlocked()
    version = db.scalar(select(EmailVersion).where(
        EmailVersion.template_id == template.id, EmailVersion.created_at <= event.created_at
    ).order_by(EmailVersion.id.desc()).limit(1))
    if version:
        template = TemplateInput(**version.snapshot)
    detail = resolve_for_recipient(db, user, event)
    if not detail:
        # Do not render the custom template without record access: its text and
        # variables may contain information beyond the approved summary.
        from src.app.domain_events.content import safe_summary
        summary = safe_summary(db, event)
        label = tr(CATALOG[event.event_type].label)
        generic = TemplateInput(name="Activity summary", button=tr("Open in Flocki"), subject=label if summary else tr("New Flocki notification"),
                                heading=label if summary else tr("You have a new notification"),
                                body=tr("Sign in to Flocki to view this activity or request access."))
        return render(generic, {}, recipient, link, activity_details=summary or "")
    from src.app.domain_events.content import details
    values = context(db, user, event, detail, recipient)
    values["event.details"] = details(db, event)
    if getattr(rule, "step_id", None) or getattr(rule, "column_id", None):
        values["event.label"] = CATALOG[rule.event_type].label
    return render(template, values, recipient, link, activity_details=values["event.details"])
