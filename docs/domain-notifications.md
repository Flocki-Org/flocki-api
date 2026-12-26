# Flocki domain notifications

Notification Rules decide **when**, **who**, and **how** to notify. The Slack integration only supplies the connection, previously approved destinations and channel privacy settings. A Flocki calendar event is a separate concept from an internal domain event. No new external broker, process or per-event thread is required.

## Delivery flow

1. The code handling a business change registers its stable event key in the code catalogue. Startup seeds the database catalogue, which powers the rule editor.
2. The write adds a small envelope to the same transaction: event key, entity ID, optional actor ID and an optional group ID, and timestamp. It never copies person names, addresses, sermon content, or task instructions. Rollbacks publish nothing.
3. An async task polls work every 30 seconds, using an async database driver and a single connection. The API lifespan starts this processor in-process. The same loop can run apart from the HTTP API with `python -m src.app.domain_events.worker`. It claims rows with PostgreSQL `FOR UPDATE SKIP LOCKED`, a 120-second lease and a unique claim token, then commits before any provider network call. Fan-out stays in bounded batches. Each group page writes deliveries and advances `rule_cursor` / `audience_cursor` in the same transaction. `dispatched_at` is set only after the last page, and a delivery is not claimed until then. A crash between pages resumes from the stored cursors. Unique keys `(tenant_id, event_id, target_kind, target_id)` make a repeated page a no-op, so resume neither duplicates nor drops a destination. `target_kind` encodes provider and purpose: `person` is the inbox, `email` is email, `slack_dm` is a Slack direct message, and `channel` is a Slack channel post. Two purposes to the same destination therefore remain distinct rows. Duplicate destinations for the same event and purpose are coalesced; all distinct destinations are evaluated. New or changed rules apply to future events, not old backlog. Expired leases are recovered on the next poll. A stale worker cannot complete a delivery after another worker has claimed it. The shared worker rotates active tenants each poll, keeps tenant and provider concurrency at 1 to match the dispatcher pool, and logs structured counters for fan-out, send, block, retry, uncertain result, replay and prune.
4. A configured notification recipient can receive an alert regardless of source access. The private receipt link opens only for that signed-in recipient and rechecks current access; the recipient can explicitly request access instead. No raw item ID or non-shareable details are shown without access. This sends a Flocki inbox notice to authorised administrators who can see the source. It never grants access automatically. A shared content formatter supplies event-specific summaries to inbox, email, Slack, and Telegram. Approved direct recipients and shared destinations may receive sermon title/passage/preacher/series, final service operational details (date, time, theme, leader, worship team, roster and running order), and public calendar metadata even without source access. Group-matched private calendar metadata remains limited to the approved group destination. Verified Telegram recipients without Flocki accounts receive the same safe summary but no private receipt link. Private People Flow, person and ministry-task details require current recipient access, or a strictly verified Slack audience whose permitted members all have access. Telegram cannot establish complete chat membership, so those private items remain generic there. No personal contact information, pastoral notes, sermon outlines/manuscripts, or private service-plan notes are sent. For recipients with record access, email templates retain their configured formatting and include missing activity details; authors can position the full summary using `{{event.details}}`. Without record access, emails use the standard layout with only the allowlisted safe summary and access-request link, never the custom text or variables. Content is rendered from current tenant-local records immediately before sending (inbox on read), not persisted in event payloads. Long chat messages are bounded with a link or direction to Flocki for additional details. Channel sharing and existing strict membership checks are enforced at send time. Inbox and Slack DM rules can address one person or a group. Group memberships are expanded a page at a time and checked again when sending; overlapping rules coalesce per person and delivery method. A Slack DM only reaches an account with a verified workspace link and Slack DMs enabled; opening the item still enforces access. **Filter activity** controls which source activity triggers the rule, not its recipients. **Any** covers the workspace; optional filters only appear for the event types that declare them below. **Recipient** controls who receives it; selecting one person does not broadcast to the church.
5. Transient Slack and email failures retry with exponential backoff from three minutes, jitter, and any longer provider `Retry-After`, with at most eight attempts. Queued work survives process restarts. Delivery is not exactly-once: a timeout or lost response after the provider accepted the message is recorded as an uncertain result and retried, which can duplicate the external message. The worker does not invent a provider idempotency key. Inbox notices older than 30 days are pruned in small batches. Domain events and delivery rows are kept so uniqueness and audit history remain. An administrator can replay a `failed`, `blocked` or `obsolete` delivery through `POST /notification-rules/deliveries/{id}/replay`. Replay refuses a successful send and rechecks the current rule, mapping and destination, so a revoked channel or unlinked Slack account is not resent. On Render Free, dispatch pauses when the API sleeps and resumes on wake; no keepalive is added. An in-process worker is acceptable for that plan. Production needs an always-on process, either the API or `python -m src.app.domain_events.worker`, if delivery delay during sleep is unacceptable. Slack settings, directory, email-match and channel-inspection requests read what they need, release the database session, then call Slack.

Admins can set church-wide rules. Delegated editors manage only qualifying groups; their authority, destination approvals and recipient access are checked again at dispatch. Nothing sends unless a matching rule exists. The existing personal inbox subscriptions, task notifications and Slack mappings keep working while this rolls out.

## Predefined activity filters

| Event key | Available filters |
| --- | --- |
| `sermon.created`, `sermon.share_ready` | None. Ready to share does not mean published publicly. |
| `person.created` | None |
| `calendar.event_created` | Owning group, if assigned |
| `people_flow.enrolled`, `people_flow.task_assigned`, `people_flow.task_advanced`, `people_flow.task_completed` | Assigned group, when present |
| `service_plan.finalized` | None. Finalisation is a church-wide change; choose Worship Team, Service Leaders or another audience as the recipient. |
| `ministry_task.column_entered`, `ministry_task.column_left` | None. Each rule is bound to one ministry task column. |

## Developer rule

When adding a meaningful domain transition, update the catalogue, call `publish(db, key, entity_id=…, actor_id=…, scope_id=…)` after validation and before the transaction commits, and add tests for the public write path, rollback and repeated no-op commands. Declare only filters the producer can tag reliably. Delegated editors require a group they manage. Do not emit on reads, unsuccessful commands, harmless form saves or every individual low-level row write. Include the relevant visibility policy and tenant-local scope. Extend `domain_events/content.py` with deliberate allowlisted fields, add tests for each supported transport and verify private fields never leak. Review high-volume imports deliberately. Use more specific business events rather than treating all writes as “updated”.

Next passes: inventory remaining domain transitions and migrate existing notification producers deliberately; add searchable rule/delivery history UI and target-specific templates; add email or Teams adapters without changing producers. Kafka or another broker, if ever needed, consumes the same durable envelopes after commit rather than being called from API requests.

## Rollout

Deploy the API before the editor. Start with a single Flocki inbox rule, exercise a real change, then test a Slack rule against an approved demo channel. A previously worship-filtered finalisation rule is paused and shown as needing review rather than broadened; an administrator can edit it, review the recipient and explicitly re-enable it. Other rules and previous messages are unchanged.

### Slack settings versus notification rules

**Slack → Channel mappings** approves group-to-channel connections and their membership policy. It never creates an event trigger. **Notification rules** decides which activity sends to an approved channel. The upgrade derives initial approvals from existing Slack routes, preserving distinct group and channel pairs.

Existing service-plan and interactive People Flow routes keep running for continuity while their channel remains approved. Removing a mapping stops legacy sends to that channel and revokes access through its existing channel task buttons; it does not unlink Slack accounts. Avoid setting the same trigger and channel in both systems until interactive deliveries are migrated. Separating the triggers completely is a later cutover, not a destructive config migration.

## Personal roster invitations

Publishing a ministry roster or replacing a rostered reader or preacher queues an invitation for each assigned person. Active team members each get an independent invitation. Drafts do not send anything. People already on a published roster can respond in My Assignments after rollout. Deployment does not send historical invitations.

Each invitation belongs to an assignment and a People profile. The API writes these records in the roster transaction. The existing notification dispatcher checks publication, current membership, schedule, and destination before delivery. These are direct requests for a personal decision, so there is no general notification rule or channel broadcast. A linked Flocki account also gets a personal inbox item. The inbox and My Assignments do not require directory or ministry read access.

1. A verified, enabled Slack DM takes priority. For someone without an account, open Slack settings, choose People, review automatically suggested one-to-one matches between People directory email addresses and Slack, then select and explicitly link them (up to 50 per batch). Links belong to the person, even when they have no Flocki login. An associated active account can use that verified link for permitted account notifications; old roster-only links and manually verified account links keep their existing meaning. New connections request email matching permission by default; older connections may need a reconnect. Profile links grant no account access or channel permissions. Unlink them in the same tab.
2. If Slack is unavailable or delivery is blocked, the worker tries email using the existing Mailtrap settings and sending limits. Flocki accounts require an active email subscription and respect roster and group exclusions. People without an account use the primary address on their People profile. They can unsubscribe from roster emails or all notifications using the email footer.
3. Each message offers three links. Opening a link previews the current details. Only an explicit confirmation submits the first answer. The three links share one random credential, stored only as a digest. Anyone holding that private link can make the first response, so recipients should not forward it. The link stops working after a reply, cancellation, reassignment or the duty start. Untimed duties close at the end of the day in Johannesburg. Changes require the signed-in account linked to the assignee.
4. My Assignments shows a rolling 30 days in South African time and can page forward. Moved services follow the current date. A decline prevents the person being automatically selected for a new reading or preaching assignment. Existing saved plans remain under the planner's control.

Deploy the web route before publishing with the updated API. The API applies revision 037 at startup. Use the existing HTTPS web origins for each enabled transport (`FLOCKI_SLACK_WEB_ORIGIN` and `FLOCKI_EMAIL_WEB_ORIGIN`). No new worker, cron job, Slack callback or secret is required.

## People Flow step rules (revision 040)

The central rules list and a saved step edit the same rule IDs. For new steps the flow save validates and inserts pending rules in its transaction. Managing a step rule requires global notification management and People Flow management. Recipients are people or groups. Assignment and permissions remain separate.

Step entry matches enrolment and advancement. Step completion matches the step left during advancement or final completion. These are filters on one event, so overlapping destinations share a delivery key. Reopening a step sends no entry notification. A restricted entry inbox receipt is recorded immediately. Other deliveries use the normal queue. Interactive task messages still use the task integration.

## Ministry task column rules (revision 045)

The central rules list and the ministry tasks board edit the same rule IDs. Creating a task publishes column entry for the starting column. Moving a task publishes one event that records the column left and the column entered. A save that leaves the column unchanged publishes nothing. Managing a column rule requires ministry task management for that board. Church-wide notification managers can also edit those rules. Recipients are people or groups. A recipient who can open the board sees the task title and a link to the board.

Deploy the API first, then refresh web clients. Startup applies revision 045 and seeds the two column events. A column with notification rules cannot be deleted until those rules are removed.

## Profile Communications: Slack linking

The authenticated Person profile Communications tab consumes
`GET /integrations/slack/people/{person_id}`. Only an integration manager or
the signed-in account's own Person may inspect this limited status. It
distinguishes a verified link, stale/review-needed link, pending legacy
verification, unlinked profile, and disconnected workspace. Legacy verified
login links still occupy their actual linked Person. Archived and unknown
profiles cannot be linked.

Integration managers can explicitly request a suggestion using
`GET /integrations/slack/people/{person_id}/email-match`. The same full,
tenant-scoped, exact one-to-one matching rules used by the bulk Slack settings
apply, but only the requested Person's candidate is returned. No link is
created by a GET, and no general Slack directory is exposed on the profile.
`POST /integrations/slack/people/{person_id}/email-match` accepts that candidate's
reviewed proof. Approval rechecks the administrator's current access after
provider I/O and rejects a proof for any other Person. The existing installation
lock, workspace/token checks, duplicate prevention and email-digest validation
still apply. A Person with no Flocki account can link without creating one.
No new credentials, database migration or notification delivery path is needed.
