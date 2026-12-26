"""Explicit shared vs tenant-owned table classification.

Every PostgreSQL table must appear in exactly one of these sets. CI compares
the live catalogue to this classification.
"""

from __future__ import annotations

# Control-plane and catalogue tables. Never tenant-scoped.
SHARED_TABLES = frozenset({
    "schema_migrations",
    "domain_event_types",
    "tenants",
    "tenant_provisioning_credentials",
    "telegram_integrations",
    "trello_board_registry",
    "trello_webhook_registrations",
})

# Compatibility views over renamed ministry tables. Not separate data.
SHARED_VIEWS = frozenset({
    "departments",
    "department_people",
    "department_groups",
})

# Mapped tables, association tables, migration-only tables and the lyric index.
TENANT_TABLES = frozenset({
    "church",
    "church_website",
    "website_publications",
    "website_images",
    "users",
    "browser_sessions",
    "account_links",
    "user_profile_avatars",
    "access_roles",
    "access_role_grants",
    "access_person_roles",
    "access_account_roles",
    "access_group_roles",
    "access_ministry_policies",
    "access_ministry_bindings",
    "ministry_membership_requests",
    "app_roles",
    "role_assignments",
    "audit_logs",
    "navigation_preferences",
    "dashboard_layouts",
    "people",
    "person_emails",
    "person_phones",
    "social_media_links",
    "emergency_contacts",
    "person_relationships",
    "people_categories",
    "person_category_links",
    "person_status_history",
    "service_types",
    "person_service_types",
    "reference_values",
    "addresses",
    "people_addresses",
    "households",
    "household_people",
    "people_images",
    "household_images",
    "saved_people_views",
    "report_definitions",
    "report_attendance_meetings",
    "report_attendance_marks",
    "custom_field_tabs",
    "custom_field_definitions",
    "custom_field_options",
    "custom_field_values",
    "group_categories",
    "group_roles",
    "groups",
    "group_memberships",
    "group_images",
    "ministries",
    "ministry_people",
    "ministry_groups",
    "ministry_roster_settings",
    "event_types",
    "event_type_ministries",
    "event_series",
    "event_occurrences",
    "attendance_changes",
    "attendance_visitors",
    "service_plan_items",
    "service_item_assignment_responses",
    "named_service_templates",
    "service_handovers",
    "venues",
    "venue_images",
    "group_venues",
    "songs",
    "authors",
    "author_songs",
    "sheets",
    "song_lyric_index",
    "sermon_series",
    "sermons",
    "ministry_duty_assignments",
    "ministry_duty_replies",
    "roster_preferences",
    "team_lineups",
    "roster_absences",
    "roster_positions",
    "roster_capabilities",
    "roster_defaults",
    "roster_requirements",
    "roster_seats",
    "roster_history",
    "roster_omissions",
    "roster_coverage_requests",
    "ministry_task_columns",
    "ministry_tasks",
    "ministry_task_comments",
    "people_flows",
    "people_flow_revisions",
    "people_flow_steps",
    "people_flow_enrolments",
    "people_flow_events",
    "people_flow_deliveries",
    "people_flow_comments",
    "notification_subscriptions",
    "notification_watches",
    "notification_inbox",
    "notification_email_templates",
    "notification_email_versions",
    "notification_email_counters",
    "notification_email_suppressions",
    "domain_notification_rules",
    "domain_events",
    "domain_notification_deliveries",
    "domain_notification_access_requests",
    "slack_state",
    "slack_delivery",
    "telegram_config",
    "telegram_updates",
    "trello_oauth_states",
    "trello_connections",
    "trello_board_mappings",
    "trello_column_mappings",
    "trello_sync_outbox",
    "trello_sync_inbox",
    "trello_task_mappings",
    "trello_sync_conflicts",
    "trello_member_mappings",
    "trello_comment_mappings",
    "trello_sync_runs",
    "trello_sync_audit",
    "telegram_person_links",
    "telegram_challenges",
    "telegram_group_maps",
    "telegram_interactions",
    "media_items",
    "external_references",
    "import_errors",
})

# schema.table for objects outside public.
TENANT_QUALIFIED = frozenset({
    "flocki_lyrics.song_lyric_index",
})

RESERVED_SLUGS = frozenset({
    "www", "admin", "slack", "api", "auth", "mail", "assets",
    "app", "static", "cdn", "status", "health", "healthz",
})

SLUG_PATTERN = r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$"

STATUSES = frozenset({"pending_setup", "active", "suspended", "archived"})

# Deterministic UUIDs so migration, media namespacing and tests agree.
CITYCHURCH_ID = "8f3c1a2e-6b47-4d91-9c0a-1e7b5d4a2f10"
MIDRAND_ID = "2a9d7c14-5e83-4b6f-a1d0-9c8e7b6a5f42"
CITYCHURCH_SLUG = "citychurch"
MIDRAND_SLUG = "midrandchapel"

RUNTIME_ROLE = "flocki_runtime"
CONTROL_ROLE = "flocki_control"
TENANT_SETTING = "flocki.tenant_id"
CONTROL_SETTING = "flocki.control_plane"
