# People custom fields — first release

Flocki uses the existing typed Person custom-field value tables, not User
accounts. A church superadmin can create profile tabs and definitions, set
their display order, and archive or restore them without deleting answers.
Each tab has separate role allowlists for readers and editors. A role is an
authorization grant, not a ministry identity. Delegated readers also need
global People View and Custom fields View; editors require People Edit and
Custom fields Edit. Sensitive tabs additionally require People Sensitive View
and, for editing, People Sensitive Edit. No role selected means superadmin only.

Migration 069 adds a tenant-owned tab table and nullable tab reference. Existing
uncategorized fields remain in administrator-only Additional details; explicitly
move them into a reviewed tab to delegate access. Existing values are not rewritten.
The migration installs forced tenant RLS, same-tenant tab references and a
generated Person key with a same-tenant FK for new/changed answers. Existing
orphan rows, if any, are retained for review rather than silently wiped.
New answers must reference an existing Person. A section's sensitivity can be
changed only by a superadmin; setting sensitive always disables self-service.

Use GET/PATCH /people/{person_id}/custom-fields/profile for the grouped view,
permissions and revision-bound changes. The own-account endpoint
/auth/me/custom-fields derives the Person from the authenticated account;
hidden/read-only/fill-once/editable modes apply only on non-sensitive tabs.
Fill-once and revision checks are serialized; omitted values are unchanged,
explicit null clears optional answers. Updates validate the entire batch
before writing and audit only field IDs. The legacy flat GET/PUT route uses
the same policy. Legacy full-person responses redact custom answers for
non-superadmins; use the grouped endpoint for delegated editing. Existing
single-field directory filtering and CSV row filtering check field access;
saved filters that lose access return 403, not a broader directory.

Schema edits never change an existing field type. Retiring options retains
their labels and saved values, and they cannot be newly selected. No
automatic backfill. The legacy importer is restricted to superadmins when it
includes custom fields, does not overwrite classified definitions or store
new answer values in raw import history. Merge remains superadmin-only.

## Follow-on increments

- Multi-condition typed filters, dynamic columns and CSV selection, reviewed
  bulk updates and richer import mappings.
- Secure private file fields, profile-update forms and optional workflows,
  expiration reminders and check-in display.
- More granular delegated schema management and category/group applicability,
  create-person inline field editing, and performance/load measurements.

No custom field answers are sent to Slack, Telegram or email by default.
Roll out API before Web. Review access settings for legacy fields before
delegating access.
