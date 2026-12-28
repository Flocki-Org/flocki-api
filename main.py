import asyncio
import hashlib
import logging
import os
from contextlib import asynccontextmanager

from src.app.monitoring import init_monitoring

# Initialise before importing the application modules so startup errors are covered.
if __name__ != "__main__":
    init_monitoring()

import uvicorn
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.app.i18n import LanguageMiddleware, MessageError, message_error_response
from src.app import geocoding
from src.app.venues import router as venue_routes
from src.app.access import directory as access_directory, router as access_router
from src.app.access.policy import enforce_access
from src.app.website import router as website
from src.app.access.service import bootstrap_superadmin
from src.app.church.routers import church
from src.app.church.demo_logo import install_demo_logo
from src.app.config import settings
from src.app.database import SessionLocal, engine, init_db, running_on_render
from src.app.tenancy.gateway import verify_gateway_configuration
from src.app.tenancy.middleware import TenantGatewayMiddleware
from src.app.tenancy.router import router as tenant_router
from src.app.tenancy.platform import platform_app
from src.app.domain_events import dispatch as domain_dispatch
from src.app.domain_events.registry import seed_catalogue
from src.app.images.routers import image
from src.app.media.routers import media
from src.app.customfields.routers import customField
from src.app.dashboard.routers import dashboard
from src.app.departments.routers import department
from src.app.events.routers import event, handover, named_template, planning_reference, planning_songs
from src.app.groups import member_maps
from src.app.navigation import router as navigation
from src.app.groups.routers import group
from src.app.imports.routers import importer
from src.app.people.routers import address, catalogue, directory as people_directory, household, person
from src.app.users.daos.userDAO import UserDAO
from src.app.users.factories.userFactory import UserFactory
from src.app.users.models.database.models import User
from src.app.users.routers import account, login, profile, user
from src.app.users.services.passwordUtil import PasswordUtil
from src.app.users.services.userService import UserService
from src.app.worship.routers import booklet, song
from src.app.worship.services import lyric_index
from src.app.sermons import router as sermons
from src.app.search import router as global_search
from src.app.notifications import router as notifications
from src.app.people_flows import router as people_flows
from src.app.rosters import router as ministry_rosters
from src.app.notifications.service import install as install_notifications

install_notifications(SessionLocal)

# Ensure every SQLAlchemy model is registered on Base before init_db().
from src.app.church.models.database import models as church_models  # noqa: F401
from src.app.media.models.database import models as media_models  # noqa: F401
from src.app.groups.models.database import models as group_models  # noqa: F401
from src.app.customfields.models.database import models as custom_field_models  # noqa: F401
from src.app.departments.models.database import models as department_models  # noqa: F401
from src.app.events.models.database import models as event_models  # noqa: F401
from src.app.dashboard.models.database import models as dashboard_models  # noqa: F401
from src.app.imports.models.database import models as import_models  # noqa: F401
from src.app.audit.models.database import models as audit_models  # noqa: F401
from src.app.people.models.database import models as people_models  # noqa: F401
from src.app.users.models.database import models as user_models  # noqa: F401
from src.app.worship.models.database import models as worship_models  # noqa: F401

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("flocki-api")


def verify_signing_configuration() -> None:
    if not running_on_render():
        return
    key = settings.flocki_secret_key.encode()
    # The previously checked-in fallback is not an acceptable production key.
    retired_key = "74e25ec3414a8ca31c806c7ea3c2025acb7ae40bf7644ad3eb4f3599ffd89a2f"
    if "flocki_secret_key" not in settings.model_fields_set or len(key) < 32 or hashlib.sha256(key).hexdigest() == retired_key:
        raise RuntimeError("Configure a new, strong FLOCKI_SECRET_KEY in Render before deploying access management.")


def seed_dev_admin(db) -> None:
    password = settings.flocki_dev_admin_password
    if running_on_render() or not password:
        return
    dao = UserDAO(db=db)
    password_util = PasswordUtil()
    if not dao.get_user_by_name("admin@flocki.org"):
        service = UserService(user_factory=UserFactory(password_utils=password_util), user_DAO=dao,
                              password_utils=password_util)
        service.create_user(User(first_name="Flocki", last_name="Administrator", email="admin@flocki.org", mobile_number="", password=password))


@asynccontextmanager
async def lifespan(app: FastAPI):
    verify_signing_configuration()
    verify_gateway_configuration()
    init_db()
    from src.app.seed import seed_reference_data
    from src.app.tenancy.classification import CITYCHURCH_SLUG
    from src.app.tenancy.context import tenant_context
    from src.app.tenancy.registry import lookup_tenant
    from src.app.tenancy.session import bind_registry_session, bind_request_session

    seed_reference_data()
    with SessionLocal() as db:
        bind_registry_session(db)
        citychurch = lookup_tenant(db, CITYCHURCH_SLUG)
    if citychurch and citychurch.status == "active":
        with tenant_context(citychurch):
            with SessionLocal() as db:
                bind_request_session(db)
                seed_dev_admin(db)
                try:
                    bootstrap_superadmin(db)
                except RuntimeError:
                    logger.info("CityChurch RBAC bootstrap deferred until an administrator exists.")
    try:
        if citychurch and citychurch.status == "active":
            with tenant_context(citychurch):
                with SessionLocal.begin() as db:
                    bind_request_session(db)
                    install_demo_logo(db)
    except Exception:
        logger.exception("Could not install demo branding. Will retry on next startup.")
    logger.info("Startup complete")
    stop_lyrics, lyric_task = lyric_index.start()
    stop_domain = asyncio.Event()
    domain_task = asyncio.create_task(domain_dispatch.run(stop_domain, domain_dispatch.make_engine(engine.url)))
    stop_slack = asyncio.Event()
    slack_task = asyncio.create_task(run_outbox(stop_slack)) if os.getenv("FLOCKI_SLACK_KEY") else None
    from src.app.telegram.processor import run as run_telegram_updates
    stop_telegram = asyncio.Event()
    telegram_task = asyncio.create_task(run_telegram_updates(stop_telegram))
    from src.app.trello.worker import run as run_trello_sync
    stop_trello = asyncio.Event()
    trello_task = asyncio.create_task(run_trello_sync(stop_trello))
    geocoding.start_worker(SessionLocal)
    try:
        yield
    finally:
        geocoding.stop_worker()
        stop_lyrics.set()
        lyric_task.cancel()
        stop_domain.set()
        await domain_task
        if slack_task:
            stop_slack.set()
            await slack_task
        stop_telegram.set()
        await telegram_task
        stop_trello.set()
        await trello_task


_docs = None if running_on_render() else "/docs"
_redoc = None if running_on_render() else "/redoc"
_openapi = None if running_on_render() else "/openapi.json"

app = FastAPI(
    title="Flocki API",
    docs_url=_docs,
    redoc_url=_redoc,
    openapi_url=_openapi,
    description=(
        "Church management API. People profiles cover contact details, households, "
        "family relationships, categories, custom fields, membership and archiving. "
        "Groups cover categories, configurable roles and memberships. "
        "Departments are a hierarchy that can link people and groups. "
        "Events cover configurable types, once-off and recurring schedules, per-date overrides "
        "and cancellations, and an order of service for worship services that feeds song usage "
        "and CCLI reporting. "
        "POST /imports/elvanto loads an Elvanto-shaped export idempotently."
    ),
    lifespan=lifespan,
    dependencies=[Depends(enforce_access)],
)

app.mount("/platform", platform_app)
app.include_router(venue_routes.router)
app.include_router(website.router)
if settings.flocki_serve_website_api:
    app.include_router(website.public_router)
app.include_router(catalogue.router)
app.include_router(people_directory.router)
app.include_router(person.router)
app.include_router(user.router)
app.include_router(account.router)
app.include_router(access_router.router)
app.include_router(access_directory.router)
app.include_router(login.router)
app.include_router(global_search.router)
app.include_router(notifications.router)
from src.app.slack import router as slack_router, run_outbox
app.include_router(slack_router)
from src.app.telegram.router import router as telegram_router, webhook_router as telegram_webhook_router
app.include_router(telegram_router)
app.include_router(telegram_webhook_router)
from src.app.trello.router import router as trello_router, callback_router as trello_callback_router, webhook_router as trello_webhook_router
app.include_router(trello_router)
app.include_router(trello_callback_router)
app.include_router(trello_webhook_router)
from src.app.domain_events.router import router as domain_notification_router
app.include_router(domain_notification_router)
from src.app.domain_events.access_requests import router as domain_access_requests_router
app.include_router(domain_access_requests_router)
app.include_router(people_flows.router)
from src.app.ministry_tasks.router import router as ministry_tasks_router
app.include_router(ministry_tasks_router)
from src.app.reporting.router import router as reporting_router
app.include_router(reporting_router)
app.include_router(profile.router)
app.include_router(household.router)
app.include_router(media.router)
app.include_router(image.router)
app.include_router(address.router)
app.include_router(church.router)
from src.app.events import attendance
app.include_router(attendance.router)
app.include_router(event.router)
app.include_router(named_template.router)
app.include_router(planning_reference.router)
app.include_router(planning_songs.router)
app.include_router(handover.router)
app.include_router(sermons.router)
app.include_router(song.router)
app.include_router(booklet.router)
app.include_router(dashboard.router)
app.include_router(customField.router)
app.include_router(member_maps.router)
app.include_router(navigation.router)
app.include_router(group.router)
app.include_router(department.router)
app.include_router(ministry_rosters.router)
app.include_router(importer.router)
app.include_router(tenant_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.flocki_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_exception_handler(MessageError, message_error_response)
app.add_middleware(LanguageMiddleware)
app.add_middleware(TenantGatewayMiddleware)


@app.get("/")
def index():
    return "Flocki"


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


if __name__ == "__main__":
    port = int(os.environ.get("PORT", settings.flocki_app_port))
    # reload breaks multi-worker / Render deploys; only use it for local dev.
    use_reload = not running_on_render() and os.environ.get("FLOCKI_RELOAD", "1") == "1"
    logger.info("Listening on port %s (reload=%s)", port, use_reload)
    uvicorn.run("main:app", host="0.0.0.0", reload=use_reload, port=port)
