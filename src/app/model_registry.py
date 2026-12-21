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
    from src.app.ministry_tasks import models as ministry_task_models  # noqa: F401
    from src.app.domain_events import models as domain_event_models  # noqa: F401
    from src.app import slack  # noqa: F401
    from src.app import geocoding  # noqa: F401
