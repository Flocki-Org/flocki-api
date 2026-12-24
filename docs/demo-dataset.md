# Demo dataset coverage

The seeder runs only inside a pending, explicitly demo tenant's setup
transaction. It validates that the first administrator and church have been
created, rejects an already populated People directory, uses synthetic names
and never commits, calls an external API or publishes delivery jobs.

The data covers:
- People directory: 36 fictional people in 12 households, category memberships,
  family links, coarse fictional map addresses, lifecycle diversity and custom field values.
- All 14 predefined ministries, each enabled for events, roster and tasks,
  with team/group membership; worship has two teams and Bible study has two
  groups, along with their automatic aggregate groups.
- Calendar: eight example event series (recurring, special, ministry and
  fellowship); two example venues; ten saved Sunday occurrences with historical
  attendance registers and service plans, past finals and future drafts.
- Rosters: service leading, preaching, corporate Bible reading, hospitality,
  ushers and worship commitments; sample acceptance replies and worship positions,
  capabilities and default seats.
- Eight public-domain hymn title/author metadata records with keys and themes;
  ten fictional sermon records and a sermon series, and a reusable service template.
- 42 ministry tasks across a three-column board per ministry, comments and
  individually assigned tasks; six newcomer flow cards and comments.
- Dashboard widget layout, example inbox notification and a disabled notification
  rule, terminal delivery history and example email template.
- A published **fictional** sample website with visit, event and sermon sections.
  No actual contact information, website images, administrator contact details,
  location or sermon video are published.

Intentionally not seeded: real account credentials or additional logins,
email addresses or phone numbers for fictional people, third-party integrations,
provider credentials, pending notification jobs, copyrighted lyrics, protected
sheet music, media files, actual home addresses, or pastoral/medical records.
Integration configuration remains disconnected. The fictional demo data is not a
migration/import of any real church.

Hard-reset deployment preflight (2026-12-24): a read-only production
catalogue check found two remaining globally scoped access-request foreign
keys (event_id and requester_id), with zero cross-tenant references in either.
Migration 061 repairs them and validates the constraints. No live rows or
schema were changed during this check.
