"""Import every SQLAlchemy model so Base.metadata is complete before create_all."""


def import_all_models() -> None:
    from src.app.venues import models as venue_models  # noqa: F401
    from src.app.website import models as website_models  # noqa: F401
    from src.app.notifications import models as notification_models  # noqa: F401
    from src.app.rosters import models as roster_models  # noqa: F401
    from src.app.access import models as access_models  # noqa: F401
    from src.app.audit.models.database import models as audit_models  # noqa: F401
    from src.app.church.models.database import models as church_models  # noqa: F401
    from src.app.customfields.models.database import models as custom_field_models  # noqa: F401
    from src.app.dashboard.models.database import models as dashboard_models  # noqa: F401
    from src.app.departments.models.database import models as department_models  # noqa: F401
    from src.app.events.models.database import handover as handover_models  # noqa: F401
    from src.app.events.models.database import models as event_models  # noqa: F401
    from src.app.groups.models.database import models as group_models  # noqa: F401
    from src.app.imports.models.database import models as import_models  # noqa: F401
    from src.app.media.models.database import models as media_models  # noqa: F401
    from src.app.navigation import models as navigation_models  # noqa: F401
    from src.app.people.models import directory as people_directory_models  # noqa: F401
    from src.app.people.models.database import models as people_models  # noqa: F401
    from src.app.sermons import models as sermon_models  # noqa: F401
    from src.app.users.models.database import models as user_models  # noqa: F401
    from src.app.worship.models.database import models as worship_models  # noqa: F401
    from src.app.people_flows import models as flow_models  # noqa: F401
    from src.app.reporting import models as reporting_models  # noqa: F401
    from src.app.ministry_tasks import models as ministry_task_models  # noqa: F401
    from src.app.domain_events import models as domain_event_models  # noqa: F401
    from src.app import slack  # noqa: F401
    from src.app.telegram import models as telegram_models  # noqa: F401
    from src.app.trello import models as trello_models  # noqa: F401
    from src.app import geocoding  # noqa: F401
    from src.app.tenancy import models as tenant_models  # noqa: F401
    _attach_association_tenant_columns()
    from src.app.tenancy.session import install_session_hooks
    install_session_hooks()


def _attach_association_tenant_columns() -> None:
    from sqlalchemy import Column
    from sqlalchemy.types import Uuid

    from src.app.database import Base

    for name in ("household_people", "group_venues"):
        table = Base.metadata.tables.get(name)
        if table is None or "tenant_id" in table.c:
            continue
        from src.app.tenancy.classification import CITYCHURCH_ID
        from src.app.tenancy.context import current_tenant_id

        table.append_column(Column(
            "tenant_id", Uuid(as_uuid=True), nullable=False, index=True,
            default=current_tenant_id, server_default=CITYCHURCH_ID,
        ))
