"""Transactional, tenant-scoped fictional data for a newly set-up demo church."""

from datetime import date, datetime, time, timedelta, UTC
from sqlalchemy import select

from src.app.church.models.database.models import Church
from src.app.customfields.models.database.models import CustomFieldDefinition, CustomFieldValue
from src.app.dashboard.models.database.models import DashboardLayout
from src.app.dashboard.services.dashboardService import WIDGET_IDS
from src.app.departments.ministry_types import BUILTIN_TYPES
from src.app.departments.models.database.models import Department, DepartmentPerson
from src.app.domain_events import models as de
from src.app.events.models.events import NamedTemplateItem
from src.app.events.recurrence import WEEKDAYS
from src.app.events.ministry_links import link_defaults_for_ministry
from src.app.events.models.database import models as ev
from src.app.groups.models.database import models as gr
from src.app.ministry_tasks.models import TaskColumn, TaskCard, TaskComment
from src.app.notifications.models import Notice, Subscription, Watch
from src.app.people.models.database import models as pe
from src.app.people_flows import models as pf
from src.app.rosters import models as ro
from src.app.sermons.models import Sermon, SermonSeries
from src.app.tenancy.context import require_tenant, in_setup_session
from src.app.tenancy.models import Tenant
from src.app.users.models.database.models import User
from src.app.venues.models import Venue
from src.app.website.models import Website, Publication
from src.app.website.schemas import Site
from src.app.worship.models.database.models import Author, AuthorSong, Song


def seed_demo_data(db, *, admin_person_id: int, admin_user_id: int, church_id: int) -> None:
    """Never commits or invokes publishers, geocoders or communication services."""
    ctx = require_tenant()
    registry = db.get(Tenant, ctx.id)
    if not in_setup_session() or registry is None or registry.status != "pending_setup" or not registry.is_demo:
        raise RuntimeError("Demo seed requires a pending demo tenant setup session")
    church = db.get(Church, church_id)
    admin = db.get(User, admin_user_id)
    if not church or not admin or admin.person_id != admin_person_id:
        raise RuntimeError("Demo setup identities do not match")
    if db.scalar(select(pe.Person.id).where(pe.Person.id != admin_person_id).limit(1)) is not None:
        raise RuntimeError("Only an empty new workspace can be seeded")

    def add(cls, **values):
        item = cls(**values)
        db.add(item)
        db.flush()
        return item

    today = date.today()
    now = datetime.now(UTC).replace(tzinfo=None)
    surnames = ["Examplebrook", "Sampleton", "Demowood", "Testfield", "Mockridge", "Fictionvale",
                "Samplegrove", "Demohill", "Exampleford", "Testworth", "Mockwell", "Fictiondale"]
    names = [("Avery", "Jordan", "Casey"), ("Morgan", "Riley", "Finley"),
             ("Taylor", "Jamie", "Reese"), ("Cameron", "Ariel", "Robin"),
             ("Alex", "Sage", "River"), ("Drew", "Blair", "Sky"),
             ("Hayden", "Marley", "Emerson"), ("Quinn", "Kendall", "Parker"),
             ("Charlie", "Frankie", "Rowan"), ("Sam", "Dakota", "Ellis"),
             ("Jules", "Harper", "Sydney"), ("Peyton", "Micah", "Remy")]
    categories = {name: add(pe.PeopleCategory, name=name, description="Fictional demo category", colour=colour)
                  for name, colour in [("Members", "#0369a1"), ("Regular attenders", "#15803d"), ("Visitors", "#b45309")]}
    people = []
    addresses = []
    for i, (surname, firsts) in enumerate(zip(surnames, names)):
        address = add(pe.Address, type="home", street_number=str(1000+i),
                      street="Fictional Demo Lane", suburb=["Midrand", "Centurion", "Fourways"][i%3],
                      city="Demo City", province="Gauteng", country="South Africa",
                      latitude=-25.95-i*.004, longitude=28.12+i*.003, geocode_status="supplied")
        addresses.append(address)
        family = []
        for j, first in enumerate(firsts):
            kind = "member" if i < 8 else ("regular_attender" if i < 10 else "visitor")
            p = add(pe.Person, first_name=first, last_name=surname, lifecycle_status=kind,
                    membership_status="member" if kind=="member" else "none",
                    date_of_birth=today-timedelta(days=(35+j*3 if j<2 else 12)*365+i*17),
                    gender="female" if (i+j)%2 else "male", marital_status="married" if j<2 else "single",
                    date_first_attended=today-timedelta(days=180-i*12), registered_date=today-timedelta(days=i),
                    preferred_contact_method="none", biography="Fictional demonstration person")
            category = categories[{"member":"Members", "regular_attender":"Regular attenders", "visitor":"Visitors"}[kind]]
            db.add(pe.PersonCategoryLink(person_id=p.id, category_id=category.id))
            db.add(pe.PeopleAddress(person_id=p.id, address_id=address.id, is_primary=True))
            family.append(p)
            people.append(p)
        household = add(pe.Household, name=surname+" household", leader_id=family[0].id,
                        address_id=address.id, notes="Synthetic demo household")
        household.people = family
        db.add(pe.PersonRelationship(person_id=family[0].id, related_person_id=family[1].id, relationship_type="spouse"))
        db.add(pe.PersonRelationship(person_id=family[0].id, related_person_id=family[2].id, relationship_type="child"))
        db.flush()

    field = add(CustomFieldDefinition, name="Demo welcome preference", description="Fictional example field",
                field_type="text", entity_type="person")
    for p in people[-6:]:
        db.add(CustomFieldValue(field_id=field.id,entity_id=p.id,entity_type="person",value_text="Demo preference"))
    group_category = add(gr.GroupCategory, name="Ministry teams", colour="#0369a1")
    study_category = add(gr.GroupCategory, name="Bible study groups", colour="#15803d")
    leader = db.scalar(select(gr.GroupRole).where(gr.GroupRole.name=="Leader"))
    member = db.scalar(select(gr.GroupRole).where(gr.GroupRole.name=="Member"))
    ministries = {}
    teams = {}
    for i, (key, name) in enumerate(BUILTIN_TYPES.items()):
        ministry = db.scalar(select(Department).where(Department.ministry_key==key))
        if not ministry:
            ministry = add(Department, name=name, ministry_key=key)
        ministry.show_in_main_menu = True
        ministry.active = ministry.events_enabled = ministry.roster_enabled = ministry.tasks_enabled = True
        ministry.address_map_enabled = key == "bible-study"
        link_defaults_for_ministry(db, ministry.id, key)
        ministries[key] = ministry
        names = ["Team A", "Team B"] if key=="worship" else (["North Bible Study", "South Bible Study"] if key=="bible-study" else [name+" Team"])
        groups = []
        for j, group_name in enumerate(names):
            group = add(gr.Group, name=group_name, department_id=ministry.id,
                        category_id=(study_category if key=="bible-study" else group_category).id)
            roster = [people[(i*3+j*7+k)%len(people)] for k in range(7 if key=="bible-study" else 5)]
            for k, person in enumerate(roster):
                db.add(gr.GroupMembership(group_id=group.id, person_id=person.id,
                         role_id=(leader if k==0 else member).id, date_joined=today-timedelta(days=100)))
            if key == "worship":
                db.add(gr.GroupMembership(group_id=group.id, person_id=admin_person_id, role_id=member.id))
            groups.append((group, roster))
        teams[key] = groups
        columns = [add(TaskColumn, ministry_id=ministry.id, name=label, position=n, marks_completed=n==2)
                   for n,label in enumerate(("To do", "In progress", "Done"))]
        for n,title in enumerate(("Prepare next meeting", "Review team arrangements", "Welcome new volunteers")):
            # Fictional historical tenure for new demos only. Never infer
            # an existing real task's entry date from its last update.
            entered = now-timedelta(days=(3,21,6)[n])
            task = add(TaskCard, ministry_id=ministry.id, column_id=columns[n].id, title=title,
                       description="Example task for the demo team", assignee_person_id=admin_person_id if n==0 else groups[0][1][n].id,
                       due_on=today+timedelta(days=n+3), position=0, created_by=admin_user_id,
                       created_at=entered, column_entered_at=None if i==0 and n==0 else entered)
            db.add(TaskComment(task_id=task.id, actor=admin_user_id, author="Demo administrator", body="Example progress note."))

    venue = add(Venue, name="Demo church hall", address_source="manual", address="Fictional Demo Lane, Demo City",
                latitude=-25.96, longitude=28.12, geocode_status="supplied")
    study_venue = add(Venue, name="Demo study venue", address_source="manual", address="Fictional Study Venue",
                      latitude=-25.94, longitude=28.13, geocode_status="supplied")
    db.flush()
    for group, _ in teams["bible-study"]:
        group.venues.append(study_venue)
        group.meeting_address_id = addresses[0].id
        group.meeting_frequency = "weekly"

    types = {item.name:item for item in db.scalars(select(ev.EventType))}
    sunday = today+timedelta(days=(6-today.weekday())%7 or 7)
    series = add(ev.EventSeries, event_type_id=types["Sunday Service"].id, title="Sunday morning worship",
                 description="Demo recurring service", start_date=sunday-timedelta(weeks=5),
                 start_time=time(9), end_time=time(10,30), frequency="weekly", interval=1, by_weekday="SU",
                 venue_id=venue.id, website_public=True, website_immediate=True,
                 attendance_mode="both", created_by_user_id=admin_user_id)
    events = [series]
    for j,(typ,title,key) in enumerate([
        ("Bible Study","North Bible Study","bible-study"), ("Prayer Meeting","Midweek prayer","prayer"),
        ("Youth / Kids","Youth gathering","youth"), ("Ministry Gathering","Worship rehearsal","worship"),
        ("Social / Community","Neighbourhood breakfast","hospitality"), ("Church Meeting","Members meeting","eldership"),
        ("Special Service","Thanksgiving service","service-leading")]):
        group, _ = teams[key][0]
        start_date = today+timedelta(days=j+1)
        events.append(add(ev.EventSeries, event_type_id=types[typ].id, group_id=group.id, title=title,
                          start_date=start_date, start_time=time(18), end_time=time(19),
                          frequency="weekly" if j<4 else None, interval=1,
                          by_weekday=WEEKDAYS[start_date.weekday()] if j<4 else None,
                          venue_id=study_venue.id if j==0 else venue.id,
                          website_public=j<5, website_immediate=True, created_by_user_id=admin_user_id))

    # Public-domain hymn titles and author metadata only; no lyrics, sheet music or recordings.
    songs = []
    for i,(title,author,key) in enumerate([
        ("Amazing Grace","John Newton","G"), ("Holy, Holy, Holy","Reginald Heber","D"),
        ("All Creatures of Our God and King","William Henry Draper","C"),
        ("Be Thou My Vision","Mary Elizabeth Byrne","D"), ("Joyful, Joyful, We Adore Thee","Henry van Dyke","G"),
        ("Praise to the Lord, the Almighty","Joachim Neander","F"), ("Rock of Ages","Augustus Toplady","C"),
        ("Crown Him with Many Crowns","Matthew Bridges","D")]):
        song = add(Song, code=f"A{i+1}", name=title, song_key=key, themes=["Worship"], tags=["Demo"])
        a = add(Author, name=author)
        db.add(AuthorSong(author_id=a.id, song_id=song.id))
        songs.append(song)
    sermons = []
    ss = add(SermonSeries, name="Demo series: Psalms", name_key="demo series: psalms", bible_book="Psalms")
    for n,passage in enumerate(("Psalm 1", "Psalm 23", "Psalm 46", "Psalm 100", "Psalm 121", "Psalm 19", "Psalm 32", "Psalm 95", "Psalm 103", "Psalm 139")):
        sermons.append(add(Sermon, title=f"Demo sermon {n+1}", passage=passage,
                           preacher_id=teams["preaching"][0][1][n%5].id, series_id=ss.id,
                           summary="Fictional sermon record for feature demonstration.", created_by_user_id=admin_user_id, share_ready=int(n<5)))
    for week in range(-5, 5):
        day = sunday+timedelta(weeks=week)
        lead = teams["service-leading"][0][1][week%5]
        group, roster = teams["worship"][week%2]
        occurrence = add(ev.EventOccurrence, series_id=series.id, original_date=day,
                         plan_status="final" if week<0 else "draft", plan_initialised=True,
                         service_theme="Praise and prayer", worship_team_group_id=group.id,
                         service_leader_id=lead.id)
        if week<0:
            marks = [1 if i%5 else 2 for i in range(len(people))]
            register = {"marks":marks,
                        "extra":[], "anonymous":3, "first":1, "room":marks.count(1)+3, "note":"Fictional attendance register"}
            occurrence.attendance_mode="both"
            occurrence.attendance_version=1
            occurrence.attendance_data={"members":[{"id":p.id,"name":p.first_name+" "+p.last_name} for p in people],
                                        "published":register}
            from src.app.reporting.attendance import project
            project(db, occurrence)
            db.add(ev.AttendanceChange(occurrence_id=occurrence.id, actor_id=admin_user_id,
                   snapshot=occurrence.attendance_data))
        for i,(kind,title) in enumerate([("prayer","Opening prayer"),("song",songs[week%8].name),
                                         ("reading","Scripture reading"),("sermon",sermons[week+5].title),
                                         ("song",songs[(week+1)%8].name)]):
            db.add(ev.ServicePlanItem(occurrence_id=occurrence.id, position=i, item_type=kind, title=title,
                     song_id=songs[week%8].id if i==1 else songs[(week+1)%8].id if i==4 else None,
                     song_key=songs[week%8].song_key if i==1 else songs[(week+1)%8].song_key if i==4 else None,
                     person_id=lead.id if i==0 else None, scripture_reference="Psalm 23" if i==2 else None,
                     sermon_id=sermons[week+5].id if i==3 else None, duration_minutes=25 if i==3 else 4))
        for key,label,kind in [("service-leading","Service leader",None),("preaching","Preacher","sermon"),
                               ("corporate-bible-reading","Bible reader","reading"),
                               ("hospitality","Welcome team",None),("ushers","Usher",None)]:
            duty = add(ro.DutyAssignment, department_id=ministries[key].id, service_series_id=series.id,
                       service_original_date=day, label=label, plan_item_kind=kind,
                       person_id=teams[key][0][1][week%5].id, purpose="service_leader" if key=="service-leading" else None, state="published" if week<2 else "draft",
                       response="accepted" if week<1 else None)
        duty = add(ro.DutyAssignment, department_id=ministries["worship"].id, service_series_id=series.id,
                   service_original_date=day, label="Worship team", group_id=group.id, state="published")
        for p in roster:
            db.add(ro.DutyReply(assignment_id=duty.id, person_id=p.id, response="accepted" if week<1 else None, delivery="skipped"))
    for i,position in enumerate(("Piano","Guitar","Vocals","Drums")):
        add(ro.Position,ministry_id=ministries["worship"].id,name=position,ordering=i)
        for group, roster in teams["worship"]:
            db.add(ro.Capability(ministry_id=ministries["worship"].id, position=position,person_id=roster[i].id))
            db.add(ro.DefaultSeat(ministry_id=ministries["worship"].id, team=group.id,
                                 ordinal=i, position=position, person_id=roster[i].id))
    db.flush()

    flow = add(pf.Flow, name="Newcomer welcome", description="Demo newcomer pathway",
               state="published", options={"flexible":False,"corrections":True,"repeat":False,"notify_actor":False},
               creator=admin_user_id)
    steps = [add(pf.Step, flow=flow.id, position=i, name=name, instructions=instructions, actions=[],
                 owner=f"user:{admin_user_id}", due_days=3)
             for i,(name,instructions) in enumerate([
                 ("New visitor","Make a welcome call."), ("Follow up","Arrange an introductory meeting."),
                 ("Connect","Introduce a Bible study group."), ("Completed","Confirm the welcome pathway is complete.")])]
    for i,person in enumerate(people[-6:]):
        run = add(pf.Run,flow=flow.id,person=person.id,step=steps[i%3].id,
                  assignee=f"user:{admin_user_id}",credits=[x.id for x in steps[:i%3]],
                  entered=now-timedelta(days=(21,16,5,3,2,1)[i]),
                  deadline=today+timedelta(days=i-2))
        db.add(pf.CardComment(run=run.id,actor=admin_user_id, author="Demo administrator",
                             step_name=steps[i%3].name,body="Example follow-up note."))
    db.add(ev.NamedServiceTemplate(name="Demo Sunday worship",name_key="demo sunday worship",
           items=[NamedTemplateItem(item_type=kind,title=title).model_dump(mode="json")
                  for kind,title in [("prayer","Opening prayer"),("song","Song to be chosen"),("reading","Bible reading"),
                                     ("sermon","Sermon"),("prayer","Closing prayer")]]))
    db.add(de.EmailTemplate(name="Demo welcome email",subject="Demo welcome",heading="Welcome",
                            body="Fictional email preview only. No message is sent.",footer="Demonstration",
                            button="Open Flocki",accent="#0369a1"))
    db.add(DashboardLayout(user_id=admin_user_id, widgets=[{"id":key,"visible":True} for key in WIDGET_IDS]))
    db.add(Subscription(user_id=admin_user_id, section="services"))
    db.add(Notice(user_id=admin_user_id, section="sermons",kind="sermon_created",target_type="sermon",target_id=sermons[0].id))
    db.add(de.Rule(event_type="sermon.created",target_kind="person",target_id=str(admin_user_id),
                   enabled=False,created_by=admin_user_id))
    event = add(de.DomainEvent,event_type="sermon.created",entity_id=sermons[0].id,actor_id=admin_user_id,dispatched_at=now)
    db.add(de.Delivery(event_id=event.id,target_kind="person",target_id=str(admin_user_id),status="obsolete",attempts=0))
    site = Site.model_validate({"name":"Fictional Demo Church","mode":"hosted","theme":"Grace","layout":"pages",
             "description":"Sample website for demonstration only",
             "pages":[{"slug":slug,"label":label,"enabled":True,"heading":label,"body":body}
                      for slug,label,body in [("home","Welcome","Explore this fictional church website."),
                      ("visit","Plan a visit","Sample service information."),("about","About","Example church information."),
                      ("events","Events","Fictional events for demonstration."),("sermons","Sermons","Example sermon listings."),
                      ("contact","Contact","This is a demonstration, not a real church.")]]})
    site_data = site.model_dump(mode="json")
    site_data["listings"] = [{"source":series.id,"kind":"services","title":series.title,"details":"Fictional Sunday service"}]
    site_data["messages"] = [{"source":s.id,"title":s.title,"passage":s.passage,"speaker":"Demo preacher",
                              "summary":s.summary,"series":ss.name} for s in sermons[:5]]
    site_data = Site.model_validate(site_data).model_dump(mode="json")
    published = add(Publication, created=now, content=site_data)
    db.add(Website(revision=1,draft=site_data,live=published.id))
    db.flush()
