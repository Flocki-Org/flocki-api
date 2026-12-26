# Trello operations

This is the API half of Trello setup. The web UI is a separate change. Live Trello was not connected. CI uses a mocked Trello OAuth and member API.

Each church authorises a church-controlled Trello account through a confidential OAuth 2.0 client with PKCE. Demo workspaces cannot start, complete, refresh, pause, revoke, or disconnect Trello.

Phase 1 covers connection states, callback state, encrypted tokens, refresh, reauthorisation, revocation, and disconnect. Phase 2 adds board and column mappings. Phase 3 adds the transactional task-sync outbox, durable webhook inbox, and workers. Phase 4 applies core bidirectional sync and field conflicts. Phase 5 adds confirmed people mappings, append-only comments, and column notification behaviour. Phase 6 adds initial import preview, activation, checkpoints, and ongoing reconciliation. Phase 7 adds operational health, conflict revalidation, job retry, sanitised audit history, metrics, and Trello status on native task payloads.

## Server configuration

Set these on the API process before anyone connects Trello:

- `FLOCKI_TRELLO_KEY`: Fernet key, at least 32 characters. Generate one with:

```sh
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

- `FLOCKI_TRELLO_CLIENT_ID` and `FLOCKI_TRELLO_CLIENT_SECRET`: confidential OAuth 2.0 client credentials.
- `FLOCKI_TRELLO_REDIRECT`: optional exact callback URL registered on the OAuth client.

`FLOCKI_TRELLO_KEY_PREVIOUS` is optional. Decrypt tries the current key, then the previous key.

If the key or client credentials are missing, Trello calls return `503` `"Trello is not configured on this server"`.

Do not put keys, client secrets, access tokens, refresh tokens, or PKCE verifiers in logs, tickets, or frontend configuration. Status responses never return tokens.

On Render, the callback URL is `https://{tenantSlug}.flocki.cloud/api/integrations/trello/callback` unless `FLOCKI_TRELLO_REDIRECT` is set. Register every callback URL on the OAuth client. Locally the callback is `FLOCKI_DEV_API_ORIGIN` plus `/integrations/trello/callback`, or `http://127.0.0.1:8000/integrations/trello/callback`.

`render.yaml` does not currently declare the Trello variables. Add them as private Render environment variables before enabling Trello in production.

Requested scopes: `read:board:trello`, `write:board:trello`, `offline_access`. Workspace listing uses `GET /members/me/boards?organization=true`, which is covered by `read:board:trello`, so `read:organization:trello` is not requested. Member-read and membership-write scopes are not requested.

## Church setup

Management routes need a signed-in account. Authorise, refresh, reauthorise, pause, resume, revoke, and disconnect require `integrations.manage`. `GET /integrations/trello` is available to a signed-in account and includes management fields only when that permission is present.

1. `POST /integrations/trello/authorize` returns an Atlassian consent URL. The API stores a short-lived single-use state bound to the tenant and initiating administrator, plus an encrypted PKCE verifier.
2. After consent, Trello redirects the browser to `GET /integrations/trello/callback`. A browser navigation is sent to `/settings/integrations/trello` with `code` and `state` and without tokens. The web app then calls the same callback as an API request, which consumes the state, exchanges the code with PKCE, checks scopes, and stores encrypted tokens.
3. Access tokens last about one hour. `POST /integrations/trello/connections/{id}/refresh` rotates the refresh token and stores the new pair. Refresh is serialised per connection.
4. `POST /integrations/trello/connections/{id}/reauthorise` starts a new consent flow for an existing connection.
5. `POST /integrations/trello/connections/{id}/revoke` clears stored tokens and marks the connection `reauthorisation_required`. Atlassian does not publish an app-side OAuth 2.0 revoke endpoint; the Trello user can also remove the grant from the Atlassian account.
6. `DELETE /integrations/trello/connections/{id}` disconnects locally and clears stored tokens.

Connection states: `pending`, `connected`, `degraded`, `reauthorisation_required`, `paused`, `disconnected`.

A Trello member already connected in the same church is rejected. Tokens stay encrypted at rest with a stored key version.

## Schema

Revision `070_trello_auth` creates tenant-owned `trello_oauth_states` and `trello_connections` with row-level security.

Revision `071_trello_mappings` creates tenant-owned `trello_board_mappings` and `trello_column_mappings`, plus the shared `trello_board_registry` uniqueness table. The registry stores a Trello board id, tenant id, and mapping id. It does not store tokens or task content.

## Board and column mappings

Mapping routes require `integrations.manage`. Permanent Trello and Flocki IDs are stored. Names are returned only as suggestions and are never applied automatically.

- `GET /integrations/trello/connections/{id}/boards` lists open boards and workspaces for a live connection.
- `GET /integrations/trello/connections/{id}/boards/{boardId}/lists` lists lists on a board.
- `GET/POST /integrations/task-sync/boards` lists or creates a mapping from one ministry board to one Trello board.
- `GET/PUT/DELETE /integrations/task-sync/boards/{id}` reads, updates direction, or unlinks a mapping.
- `PUT /integrations/task-sync/boards/{id}/columns` replaces column mappings and increments `mapping_revision`.

Validation requires one inbound destination per Trello list, many-to-one inbound mappings, exactly one default outbound list per outbound-enabled local column, direction compatibility, and open lists for outbound writes. Unmapped lists and columns are valid. A Trello board can be mapped to only one Flocki board across tenants.

Revision `072_trello_sync` creates tenant-owned `trello_sync_outbox` and `trello_sync_inbox`, plus the shared `trello_webhook_registrations` registry. The registry stores a registration id, tenant id, mapping ids, board id, and exact callback URL. It does not store tokens or task content.

## Outbox, inbox, and workers

Local task create, update, move, reorder, assignment, and comment commit with an outbox row in the same transaction. Archive, restore, delete, and labels are not enqueued. Notification, Slack, and Telegram queues are unchanged. The worker claims jobs with the shared lease helpers, revalidates mapping revision, connection status, and direction, then applies core field sync.

## Core sync and conflicts

Revision `073_trello_phase4` adds tenant-owned `trello_task_mappings` and `trello_sync_conflicts`, plus `conflict_policy` on board mappings. Default conflict policy is manual.

Synced fields are title, description, due date, column, position, and completion. Due dates convert with `Africa/Johannesburg`. A title edit keeps the card on its actual Trello list when that list still maps to the local column. Archive, restore, delete, and labels stay unsynced. Inbound writes go through the Ministry Task service.

## People, comments, and notifications

Revision `074_trello_phase5` adds tenant-owned `trello_member_mappings` and `trello_comment_mappings`.

People map to Trello member IDs. The API lists ministry people and board members, returns no automatic suggestions, and stores a mapping only after an administrator confirms it. Names and other members' emails are not used. Mapping does not create people, invite members, or grant permissions.

A task still has one local assignee. When the mapped subset changes, an unmapped local assignee stays, and unmapped Trello members stay on the card. An imported assignment sets `assignee_person_id`, so it appears in existing My Tasks.

Comments are append-only. Local comments are posted as the connected Trello account with the original author name in the text. Incoming comments keep the Trello author as `"{name} (Trello)"` and do not impersonate a Flocki user. Comment mappings persist. Edits and deletes stay independent. An uncertain comment create is paused and is not retried.

Genuine incoming column changes use the existing `ministry_task.column_entered` Notification Rules. Replaying an already applied change does not publish a second event. Bulk import can suppress those notifications. Task sync does not send email, Slack, or Telegram.

- `GET/PUT /integrations/task-sync/boards/{id}/members` lists or replaces confirmed person-to-member mappings.

## Initial import and reconciliation

Revision `075_trello_phase6` adds tenant-owned `trello_sync_runs`, plus activation cutoff, historical card IDs, excluded card IDs, and last reconciliation timestamps on board mappings.

Preview lists planned creations, updates, title-duplicate candidates, exclusions, and privacy implications. Title matches are never linked automatically. An administrator can link by ID, keep both, exclude, and choose the initial baseline. Activation rebuilds the preview and returns `409` if the fingerprint or mapping revision changed.

Activation registers the board webhook first, sets the mapping to `importing`, and returns a pollable job. Inbox and outbox jobs stay buffered until import finishes. The worker snapshots cards, applies decisions, checkpoints each card and task, replays buffered events, reconciles, then marks the mapping `active`. A failed import stays `importing` and resumes from the checkpoint without creating duplicates.

New-only mode stores the activation cutoff and historical card IDs. Later reconciliation and webhooks do not import those historical cards. Incremental reconciliation is due every 15 minutes and full reconciliation every 24 hours. A partial fetch, permission loss, or provider failure leaves mappings unchanged. A complete fetch that omits a card is recorded as missing and is not treated as deletion. Archive, restore, delete, and labels stay unsynced.

- `POST /integrations/task-sync/boards/{id}/preview` builds a preview and stores a completed preview job.
- `POST /integrations/task-sync/boards/{id}/activate` revalidates the preview and returns `202` with a job.
- `POST /integrations/task-sync/boards/{id}/reconcile` queues incremental or full reconciliation and returns `202`.
- `GET /integrations/task-sync/jobs/{id}` returns job status and progress.
- `POST /integrations/task-sync/boards/{id}/pause` and `/resume` pause or resume an active mapping.

An uncertain card create is paused for manual resolution. The worker does not write a visible marker on the card and does not retry that create.

## Operational health, retry, and audit

Revision `076_trello_phase7` adds tenant-owned `trello_sync_audit`. History stores IDs, kinds, and short sanitised details. It does not store credentials or task content. Rows older than 90 days are pruned.

`GET /integrations/task-sync/health` returns connection health, board status, last sync, conflict counts, synced task counts, webhook status, pause/resume/reconnect/disconnect/reconcile actions, queue metrics, and retryable jobs. Metrics include inbox and outbox depth, oldest pending age, dead letters, open conflicts, uncertain creates, signature failures, refresh failures, provider errors, rate limits, and reconciliation discrepancies. Structured logs contain IDs and correlation, not credentials or task content.

Conflict resolution reloads the current local task and Trello card and returns `409` if either side changed since the conflict was listed. Import-only mappings cannot apply a local value to Trello. Export-only mappings cannot import an external value.

Dead or held jobs can be retried. Uncertain creates stay paused and are not retried. Archive, restore, delete, and labels stay unsynced. Demo workspaces are refused. Tokens remain encrypted and are never returned.

- `GET /integrations/task-sync/health` returns operational health and metrics.
- `GET /integrations/task-sync/boards/{id}/conflicts` lists open field conflicts.
- `POST /integrations/task-sync/conflicts/{id}/resolve` revalidates both sides, then applies the local or external value.
- `POST /integrations/task-sync/jobs/{id}/retry` retries a failed run or a dead or held inbox/outbox job.
- `GET /integrations/task-sync/boards/{id}/history` returns sanitised audit history.
- Connection pause, resume, reauthorise, and disconnect remain on `/integrations/trello/connections/{id}/...`.

`GET /ministry-tasks/{ministry_id}` cards and `GET /my-tasks` ministry tasks include a `trello` object only when the ministry is mapped and the connection is live. `trello.status` is `synced`, `pending`, `conflict`, `failed`, or `outside_scope`. `trello.url` is present only for a mapped card and is an Open in Trello link. Local-only tasks omit `trello`. Unmapped ministries and disconnected connections keep the original native fields. Tokens are never returned. Native task editing is unchanged.

## Webhook routes

- `POST/DELETE /integrations/task-sync/boards/{id}/webhook` registers or disconnects a board webhook. Trello HTTP happens after the local commit.
- `GET /integrations/task-sync/status` returns inbox and outbox depth.
- `HEAD/POST /webhooks/trello/{opaque_registration_id}` is the callback. HEAD answers webhook creation. POST verifies `X-Trello-Webhook` against the raw body and the exact registered callback URL, persists the action, then acknowledges. Duplicate action ids are ignored. The tenant comes from the registration registry.

The version-controlled gateway accepts tenant-host `HEAD` and `POST /api/webhooks/trello/{uuid}`. This change does not deploy the gateway.


### Review hardening

New card and append-only comment creations include a reserved `[Flocki sync: …]` correlation marker in Trello. Flocki strips that marker from imported content. It is retained on the remote object until an ordinary description edit replaces it (comments are append-only). Do not remove or copy it while sync is pending. Unknown events are held if an unresolved creation makes association unsafe; Flocki does not guess based on titles. A matching webhook or board reconciliation recovers the original task mapping.

Paused connections and mappings do not run reconciliation; resume before requesting reconciliation. Requests already accepted by the provider cannot be revoked. The worker serialises each tenant across replicas using a PostgreSQL advisory lock and recoverable run claims. OAuth refresh holds a connection-row lock for the bounded refresh request, so disconnect and refresh cannot overwrite one another. Flocki supports one assignee; additional external members are preserved rather than removed implicitly.
