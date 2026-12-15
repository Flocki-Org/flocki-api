# Backend testing audit

Baseline: API main at `cd3253b` (458 passing tests). This audit prioritizes regression behavior over line-count targets. Tests do not contact production, external storage, or any church account.

| API module | Existing coverage reviewed and additional assertions | Remaining validation |
| --- | --- | --- |
| Access | Starter roles, scoped grants, account linkage, group and member-map isolation, and plan permissions. New sermon API cases test access separately from the sharing-ready flag. | Review the full role/route matrix when adding an endpoint or scope. |
| Audit | New committed audit-entry test asserts sensitive values are redacted and uncommitted entries roll back. | Bulk event retention and production reporting. |
| Church | Existing DAO/service/factory and navigation integration tests. New setup contract test confirms optional contacts may be null, invalid contacts are rejected, and only authorized accounts can create a church. | Storage-backed logo upload and infrastructure failure handling. |
| Configuration, database, JSON types | Existing PostgreSQL URL/TLS/DNS tests and SQLite fixtures; schema tests exercise JSON persistence through the model registry. | Live PostgreSQL migration locking and connection-pool recovery. |
| Custom fields | New validation cases use typed columns, explicit zero/false, date and options; non-finite decimal values rejected before storage. Option edits keep existing identities and saved values. | Full editor/import round trip for every field type and PostgreSQL precision boundary. |
| Dashboard | New per-user layout save/reset and active membership counts, independent of archived people/groups. | Additional contact and birthday edge cases. |
| Departments | New duplicate-type recovery, cycle prevention, display-name independence, Unicode normalization, and explicit Worship unpin. Existing ministry-map, schema, and roster integration tests. | Full database concurrency on competing ministry type updates. |
| Events | Existing recurrence, moves, cancellations, duplicate plans, handover, permissions, song lookups, and grouped item behavior. New roster tests strengthen plan assignment matching invariants. | Weekly boundaries across DST zones and concurrent editor writes. |
| Groups | New add/leave/rejoin regression preserves join date and notes, clears date left, and prevents duplicate membership. Existing study delegation, map privacy, and group service-plan tests. | Bulk state transitions and concurrent membership changes. |
| Images | New HTTP assertions for successful cache policy, absent image handling, and sanitized server error. | Actual object-storage disconnects and MIME validation across all upload entry points. |
| Imports | New source-scoped idempotency and bad-row isolation; public error results do not return raw payload. Existing membership/address regressions. | Mixed imported households/custom fields with round-trip export and large production-like batches. |
| Media | Existing serialization, DAO, local and S3 service tests, including protected PDF paths. | Real S3 integration outside this offline suite. |
| Notifications | New subscriber deduplication (Services and Calendar) and disabled/actor filtering. Existing publish/watch/permission integration. | Concurrency across notification creation and role changes. |
| People | Existing address, household, role/visibility, DAO, and media metadata tests. New dashboard assertions guard archived records. | Large-directory query plans and restore workflows. |
| Rosters | Existing publish, move, permission, Quick Entry atomicity, and conflict tests. New singleton matching test prevents auto-assigning ambiguous, declined, or already-filled readings. | Database-level races and a real calendar/browser session. |
| Search | Existing global relevance, plan-theme visibility, sermon access, and no sensitive notes. | Real PostgreSQL ranking on a realistic catalogue. |
| Sermons | New HTTP regressions for duplicate series, optimistic locking, share-ready access, and private notes; ownership fallback tested separately. Existing planner sync and same-day multiple services tests. | Real image payload uploads and concurrent service linking. |
| Users | Existing invitation, login, browser-session, profile, avatar, and stale-access integration. | Real OAuth provider and production proxy/cookie configuration. |
| Utilities | Existing HTTP URL, date, S3 adapter, filename and MIME checks. | Live external S3 transport not exercised. |
| Worship | Existing lyrics, labels, suggestions, booklet pagination, private sheets, song search/metadata. | Real PostgreSQL indexing/ranking and storage-scale verification. |
| Model registry, schema and seed | Existing SQLite upgrades, legacy ministry/readings migration, idempotence, and fixture reference data. | Upgrade rehearsals against backed-up PostgreSQL snapshots and deployment rollback testing. |

## Regressions reproduced against baseline

- Decimal custom fields accepted NaN and positive/negative infinity. These now return validation errors rather than reaching persistence.
- Editing a custom-field option could attempt to reinsert its existing key before deleting it, failing the whole edit. Retained options now update in place.
- Dashboard group counts treated archived groups as current and counted archived people in active memberships. Both counts now share the current membership criteria.
- The image route could convert its own not-found response into a server error; it now passes HTTP errors through.
- Accounts subscribed to both Services and Calendar could receive duplicate notices for one service. Recipient IDs are now deduplicated before insertion.

Run `python -m pytest src/tests -q`; for the added tests only, use `python -m pytest src/tests/test_module_regressions.py -q`.
