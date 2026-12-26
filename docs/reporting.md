# Reporting module — operational release checkpoint

The Reports menu uses server-provided field and operator definitions. It is
not SQL access. Reports are on-demand, private to the owner account and scoped
to the authenticated tenant. A saved definition is revalidated on each run.
No raw result rows are persisted.

## Available reports
- People: active directory, membership status, profile dates, supported
  approved non-sensitive custom fields (text, number, decimal, date,
  boolean, single select, multi-select with any/all/none comparisons);
  overdue, active, or any recorded non-draft People Flow existence.
  Related conditions use one correlated EXISTS/NOT EXISTS on the same
  active published flow enrollment (flow, step, age, due/assigned status).
  Separate relation nodes may intentionally match separate enrollments.
  Current group membership supports selected IDs and deduplicated automatic
  ministry containers. Both relation types require global source visibility.
- People Flows: one enrollment, actual current step entry date, elapsed
  days, effective due date, overdue and assignment status. Draft visibility
  follows the source permission.
- Ministry Tasks: one card, authorized boards only, completion follows
  the column flag; new cards/moves capture column-entry time. Legacy age
  remains unknown. Reordering/edits do not alter the timestamp. Trello uses
  the same service.
- Attendance by person and People + attendance: explicit single event
  series, adjustable 1–365 day local window. Current members/regular
  attendees or current members of the selected group are eligible.
  Counts distinguish explicit absence, apology and recorded presence.
  No recorded presence is **not** proof of absence. Recent confirmed
  absence requires each selected actual recent meeting to have a usable
  published mark absent for the same person and no recorded presence.
  Missing/cancelled/moved dates and unmarked/room-only data are not
  fabricated absences. Missing or invalid indexed evidence blocks negative
  conclusions. Linked visitors are resolved by ID, never a name match.
- Attendance by meeting: actual occurrence dates, register coverage, room
  totals, known minimum and first-time totals. Missing evidence is null,
  not zero; cancelled meetings are excluded. The attendance chart shows
  two distinct measures per actual meeting (room headcount and known
  minimum), filtered consistently with the detail table and independent
  of table pagination.
- First-time visitors: one active directory Person linked by verified ID
  to a named extra explicitly marked first-time in a published usable
  register in the selected series/window. Anonymous and unlinked guests
  remain aggregate-only, never inferred from names. The starter template
  filters out people with any recorded non-draft flow enrollment; it does
  not assume the first recorded visit here was the person's lifetime first.
- Filter by stable flow, step, ministry, board-column and assignee IDs.
  Count filtered rows grouped by a single scalar field; show up to 20
  group counts as a bar chart alongside detailed results.

## Rollout
Deploy API first. Migrations 078–080 add nullable task tenure and private
report/attendance tables; the runtime role has forced RLS and composite
tenant FKs. No production backfill happens during a request or startup.
An authorized superadmin can select **Prepare attendance history** in the
builder to process the next 50 stale/unindexed registers. Repeat until
complete. Revision 2 of the projection stores the explicit first-visit
mark; earlier revisions are treated as stale and rebuilt in the same
bounded backfill. Invalid source rows are surfaced as incomplete; correct
the source register to reproject it. Publication and draft changes update
the projection in the same transaction. Current verified visitor links
are resolved at report time. Data is scoped before filtering. No
attendance-wide analytic rights are granted to occurrence-only recorders.

Report permissions: reports.view, reports.create, reports.export, plus
the corresponding source permission. Superadmins receive the new
capabilities through existing access policy; delegated access must be
explicit. CSV is restricted to authorized ordinary People fields and
people.export. Custom, flow, attendance and related-record filters or
sorts cannot be used to bypass the export boundary. Report definitions are private and
optimistically versioned. Max 30 conditions, depth 3, 3 relation scopes,
20 columns, 50/200 normal page size, bounded offset, 365-day and
400-actual-occurrence attendance cap, 8s PostgreSQL statement timeout,
2 concurrent interactive runs per process. CSV cap 5,000 rows.
Pagination binds the evaluation time, tenant, actor and definition
using a signed 30-minute token. It uses current source state on each page,
not a historical database snapshot.

## Remaining rollout work
This checkpoint is not the full original multi-phase plan: broader
cross-domain relationships, historical group membership and additional
membership filters, multi-series attendance and time-bucket measures,
sharing, scheduled runs, dashboard widgets and additional source datasets
are follow-on work. Attendance individual reporting is limited to
single explicit series and administrator access. First-time visitor
reporting likewise requires a selected series and admin access. The initial historical
projection is restartable through a bounded admin action; no automatic
backfill worker yet. Validate real PostgreSQL isolation, deployment,
large synthetic data, source deletion/merge and projection reconciliation
before pilot. No production data was used for local tests.
