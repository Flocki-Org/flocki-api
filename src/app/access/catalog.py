"""The permission catalogue is application code, not user-supplied endpoint names."""

ENTITY_LABELS = {
    "integrations": "Integrations",
    "people_flows": "People Flows",
    "reports": "Reports",
    "people": "People",
    "households": "Households",
    "addresses": "Addresses",
    "groups": "Groups",
    "departments": "Departments",
    "events": "Events and event types",
    "services": "Service plans",
    "service_templates": "Service templates",
    "songs": "Songs",
    "song_sheets": "Song sheets",
    "service_booklets": "Service booklets",
    "sermons": "Sermons",
    "sermon_series": "Sermon series",
    "media": "Media",
    "church": "Church settings",
    "custom_fields": "Custom fields",
    "users": "User accounts",
    "roles": "Roles and permissions",
}
ACTIONS = {"view": "View", "create": "Create", "edit": "Edit", "delete": "Delete"}
EXTRAS = {
    "reports.export": "Export authorized reports",
    "ministry.roster_view": "View this ministry’s published roster",
    "ministry.roster_manage": "Manage this ministry’s roster",
    "ministry.groups": "Manage this ministry’s group membership",
    "integrations.manage": "Manage integrations",
    "notifications.manage": "Manage notification rules",
    "people_flows.view": "View People Flows and progress",
    "people_flows.progress": "Enrol and progress people",
    "people_flows.manage": "Manage People Flows and settings",
    "website.edit": "Edit website drafts and images",
    "website.publish": "Publish, switch and unpublish the church website",
    "people.sensitive_view": "View pastoral and sensitive personal information",
    "people.sensitive_edit": "Edit pastoral and sensitive personal information",
    "people.export": "Export the People directory as CSV",
    "people.lookup": "Look up a person by name for planning",
    "departments.assign_leaders": "Appoint and remove ministry leaders",
    "groups.members": "Manage membership of the group you lead",
    "groups.assign_leaders": "Assign and remove group leaders",
    "groups.lookup": "Look up a group by name for planning",
    "services.finalise": "Mark a service plan final",
    "service_templates.use": "Use a template in an editable service plan",
    "services.music_edit": "Edit music on a service plan",
    "sermons.private_view": "View private sermon notes and manuscripts",
    "sermons.private_edit": "Edit private sermon notes and manuscripts",
    "users.invite": "Create or cancel invites and password reset links",
    "users.revoke_sessions": "Revoke signed-in sessions",
    "services.assign_leader": "Assign a service leader",
    "song_usage.view": "View past and upcoming song use",
    "song_usage.export": "Export the song-use report",
    "roles.assign": "Assign roles to people",
    "imports.create": "Run imports",
    "imports.view": "View import history",
    "dashboard.view": "View administrative dashboard",
    "audit.view": "View administrative audit history",
}
SCOPES = {
    "ministry.roster_view": ("ministry",),
    "ministry.roster_manage": ("ministry",),
    "ministry.groups": ("ministry",),
    "notifications.manage": ("global", "group"),
    "services.view": ("global", "leading", "assigned", "team"),
    "services.edit": ("global", "leading", "assigned"),
    "services.finalise": ("global", "leading", "assigned"),
    "services.music_edit": ("global", "team", "led_group"),
    "groups.members": ("led_group",),
    "service_booklets.view": ("global", "leading", "assigned", "team"),
    "sermons.view": ("global", "own"),
    "sermons.edit": ("global", "own"),
}
# Read-only/generated and singleton resources have no standalone create or delete endpoint.
ENTITY_ACTIONS = {"reports": ("view", "create"), "integrations": (), "people_flows": (), "service_booklets": ("view",), "church": ("view", "edit")}
CATALOGUE = {}
for entity, name in ENTITY_LABELS.items():
    for action in ENTITY_ACTIONS.get(entity, ACTIONS):
        key = f"{entity}.{action}"
        CATALOGUE[key] = {"key": key, "entity": entity, "action": action, "label": f"{ACTIONS[action]} {name}", "scopes": SCOPES.get(key, ("global",))}
for key, label in EXTRAS.items():
    entity, action = key.split(".")
    CATALOGUE[key] = {"key": key, "entity": entity, "action": action, "label": label, "scopes": SCOPES.get(key, ("global",))}


def grant(*keys, scope="global"):
    return tuple((key, scope) for key in keys)


STARTER_ROLES = {
    "group-leader": ("Group Leader", "Manage ordinary membership of your group and record attendance.",
        grant("groups.members", scope="led_group")),
    "bible-study-leader": ("Bible Study Leader", "Manage your study group, record attendance and use its member map.",
        grant("groups.members", scope="led_group")),
    "worship-leader": ("Worship Leader", "Manage your group and edit music on its assigned draft plans.",
        grant("groups.members", "services.music_edit", scope="led_group")),
    "ministry-coordinator": ("Ministry Coordinator", "Coordinate groups and schedules only within the granting ministry.",
        grant("ministry.roster_view", "ministry.roster_manage", "ministry.groups", scope="ministry")),
    "ministry-member": ("Ministry Member", "See the published schedule of the granting ministry.",
        grant("ministry.roster_view", scope="ministry")),
    "service-planner": ("Service Planner", "Plan all services independently of ministry membership.",
        grant("services.view", "services.edit", "services.finalise", "service_templates.use", "service_booklets.view", "songs.view")),
    "rostered-service-leader": ("Service Leader (rostered services only)", "Plan only services you lead.",
        grant("services.view", "services.edit", "services.finalise", "service_booklets.view", scope="leading")
        + grant("service_templates.use", "songs.view")),
    "superadmin": ("Superadmin", "Full access, including administration and private material.", ()),
    "elder": ("Elder", "Appoint leaders across groups and ministries.", grant("people.view", "people_flows.view", "people_flows.progress", "people_flows.manage", "groups.view", "people.lookup", "groups.assign_leaders", "departments.view", "departments.assign_leaders") + grant("notifications.manage", scope="group")),
    "deacon": ("Deacon", "Appoint leaders across groups.", grant("people.view", "people_flows.view", "people_flows.progress", "people_flows.manage", "groups.view", "people.lookup", "groups.assign_leaders")),
    "church-office": ("Church Office", "Manage the directory, groups and calendar.", grant(
        "people.view", "people.create", "people.edit",
        "households.view", "households.create", "households.edit",
        "groups.view", "groups.create", "groups.edit",
        "departments.view", "departments.create", "departments.edit", "events.view", "events.create", "events.edit",
        "custom_fields.view", "church.view", "dashboard.view",
    )),
    "service-leader": ("Service Leader", "View, edit and finalise any service plan. Browse the Song Library without editing it.", grant(
        "services.view", "services.edit", "services.finalise", "service_templates.use", "service_booklets.view", "songs.view",
    )),
    "worship-coordinator": ("Worship Coordinator", "Manage songs and charts and plan music for assigned teams.", grant(
        "songs.view", "songs.create", "songs.edit", "songs.delete",
        "song_sheets.view", "song_sheets.create", "song_sheets.edit", "song_sheets.delete",
        "song_usage.view", "song_usage.export",
    ) + grant("services.view", "services.music_edit", "service_booklets.view", scope="team")),
    "preacher": ("Preacher", "View assigned plans and update service-facing details of your sermons.",
                 grant("services.view", scope="assigned") + grant("sermons.view", "sermons.edit", scope="own")),
    "team-member": ("Team Member", "Read service plans and booklets where you or your team are assigned.",
                    grant("services.view", "service_booklets.view", scope="assigned")
                    + grant("services.view", "service_booklets.view", scope="team")),
}
