# Telegram operations

This is the API half of Telegram setup. The web UI is a separate change. Live Telegram was not smoke-tested. CI uses a mocked Telegram API.

Each church uses its own BotFather bot. A bot already connected to another church is rejected. Demo workspaces cannot connect, enable, or send Telegram.

## Server key

Set `FLOCKI_TELEGRAM_KEY` on the API process before anyone connects a bot. The value must be a Fernet key and at least 32 characters. Generate one with:

```sh
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
```

The API encrypts bot tokens with this key. If the key is missing, shorter than 32 characters, or not a valid Fernet key, Telegram calls return `503` `"Telegram is not configured on this server"`.

`FLOCKI_TELEGRAM_KEY_PREVIOUS` is optional. Decrypt tries the current key, then the previous key, so a key rotation can finish without reconnecting every bot at once. Connect or rotate writes the token with the current key. Keep the previous key until every stored token has been rewritten.

Do not put the key, bot tokens, webhook secrets, or Telegram URLs that contain a token in logs, tickets, or frontend configuration. Status responses never return the bot token.

Optional origins:

- `FLOCKI_TELEGRAM_WEBHOOK_ORIGIN` overrides the webhook base URL in local development only.
- `FLOCKI_TELEGRAM_WEB_ORIGIN` is used for authenticated notice links. If it is unset, the Slack web origin is used.

On Render, the webhook origin is always `https://{tenantSlug}.flocki.cloud/api`, derived from the authenticated tenant even if a legacy override is set. Locally it is `FLOCKI_DEV_API_ORIGIN`, or `http://127.0.0.1:8000` if that is unset.

`render.yaml` does not currently declare `FLOCKI_TELEGRAM_KEY`. Add it as a private Render environment variable before enabling Telegram in production.

## Church setup

Management routes need a signed-in account. Connect, verify, test, enable, disable, disconnect, rotate, group mapping, and delivery history require `integrations.manage`. Person invite and revoke require the person, `people.edit`, or `integrations.manage`. Approve requires `people.edit` or `integrations.manage`.

1. Create a bot with BotFather and copy the token.
2. `POST /integrations/telegram/connect` with `{ "token": "<BotFather token>", "replace_webhook": false }`.
3. If the bot already has a different webhook, the API returns `409`. The response `detail` includes `replace_required: true`. Repeat connect with `"replace_webhook": true` only after confirming that replacement.
4. Connect registers `POST /webhooks/telegram/{integrationId}` with Telegram, stores the token encrypted, and leaves a new connection **disabled**. Rotating an already enabled bot keeps it enabled.
5. `POST /integrations/telegram/verify` checks `getMe` and that Telegram still has this church's webhook URL. Verify also migrates a previously registered, saved legacy URL to the correct tenant URL using the encrypted existing token, without changing enabled status, links, callbacks, generation, or pending updates. It rotates the secret and uses `drop_pending_updates=false`. A foreign webhook is never replaced silently. Retry Verify if migration was interrupted; do not disconnect, rotate the bot token, or reconnect just to fix its URL.
6. `POST /integrations/telegram/enable` turns delivery and inbound processing on. Enable requires a registered webhook. The error text is `"Verify the Telegram webhook before enabling"`.
7. `POST /people/{person_id}/integrations/telegram/invite` after Telegram is enabled. The person starts the bot with the one-time deep link. An administrator approves the pending link with `POST /people/{person_id}/integrations/telegram/approve`, or the signed-in person confirms it with `POST /people/{person_id}/integrations/telegram/confirm`. A previously verified Slack link is not proof of control of Telegram; every Telegram link needs explicit approval or self-confirmation.
8. Map a group with `POST /integrations/telegram/groups/challenge` after Telegram is enabled. A Telegram administrator sends the `/map` command in that group.
9. Add notification rules with `telegram_dm`, `telegram_dm_group`, `telegram_chat`, or `telegram_both`. `telegram_dm` `target_id` is a person id. A linked person with no Flocki account can receive a private notice.
10. Roster publication and reminders use the existing invitation outbox. A linked person receives a private assignment message with Accept, Decline, and Tentative buttons.

`POST /integrations/telegram/rotate` replaces the token for the **same** bot. A different bot id is rejected. `POST /integrations/telegram/test` sends a test message only after Telegram is enabled.

The webhook URL contains the opaque integration id, not the bot token. Production registration uses:

```text
https://{tenantSlug}.flocki.cloud/api/webhooks/telegram/{integrationId}
```

Telegram must send `X-Telegram-Bot-Api-Secret-Token`. The API compares that header with the stored hash. The church is resolved from the integration id, and the authenticated gateway's host-derived `X-Flocki-Tenant` must match the registry slug. Payload tenant fields are ignored.

## Gateway path

The API accepts `POST /webhooks/telegram/{integrationId}` after gateway authentication. On Render, a request without a matching `X-Flocki-Gateway-Secret` returns `403`.

The version-controlled Worker in `workers/flocki-gateway/index.mjs` handles only exact tenant-host `POST /api/webhooks/telegram/{uuid}` requests. It strips `/api`, replaces any client-supplied gateway and tenant headers, preserves the Telegram secret, excludes cookies and credentials, enforces the 256 KiB limit, and refuses upstream redirects. The wildcard church route is sufficient; the apex landing site is not a webhook endpoint.

Deploy the tested Worker on the existing wildcard route with its existing gateway secret binding intact, before deploying the API change. Verify that a credential-free POST of JSON null to the tenant URL reaches the API (JSON 422; no redirect). Then use Verify in each existing church integration to migrate its registered webhook. Do not disconnect the bot or drop pending updates.

## Migrations

The API applies versioned schema updates at startup and records them in `schema_migrations`. Telegram depends on:

| Revision | What it does |
| --- | --- |
| `063_outbox_leases` | Adds claim, lease, outcome, and provider id columns to domain deliveries, roster replies, and Slack delivery. |
| `064_telegram_config` | Creates `telegram_integrations`, `telegram_config`, and `telegram_updates`. |
| `065_telegram_linking` | Creates person links, challenges, group maps, and interactions. |
| `066_telegram_delivery` | Widens `domain_notification_deliveries.target_kind` to 32 characters. |
| `067_telegram_roster_callbacks` | Adds `bot_id`, `action`, and `message_id` to `telegram_interactions`. |

Startup also runs `create_all`, column sync, and Telegram row-level security. Take a database backup before upgrading a live database. PostgreSQL 15+ is required.

## Delivery and Render sleep

The API lifespan starts two in-process loops: the domain dispatcher, which also sends roster invitations, and the Telegram update processor. The dispatcher polls about every 30 seconds. The Telegram processor polls the enabled integration registry about every 5 seconds, claims one update per tenant with a durable lease, and checks the bot configuration generation before processing. Ordinary chat messages are never retained. Supported commands are reduced to the fields needed, cleared after processing, and dedupe IDs expire after seven days. Both stop when the process stops.

On Render Free, the web service sleeps after inactivity. While it sleeps, inbound Telegram updates are not accepted and queued Telegram, Slack, email, and roster sends pause. Telegram retries webhook delivery. After wake, pending updates and due deliveries resume. No keepalive is added. If sleep delay is unacceptable, run an always-on API process. The current `render.yaml` blueprint uses the `starter` plan.

A successful webhook response means the update was stored, not that a command, mapping, or roster reply succeeded. Disabled or demo integrations still acknowledge after storing the update as `ignored`.

## Rollback

Rollback by disabling Telegram. `POST /integrations/telegram/disable` sets the church integration disabled and invalidates outstanding challenges and roster interactions. Inbound updates are stored as `ignored`. Catalogue notices and roster invitations stop using Telegram. Slack, email, and inbox delivery continue.

Disabling keeps the encrypted token, person links, and group maps so the church can re-enable later. `POST /integrations/telegram/disconnect` removes this church's webhook when Telegram still points at it, clears the token, and revokes links and mappings.

Retain durable domain events, deliveries, roster replies, and stored updates. After a disable or a later re-enable, reconcile pending jobs rather than deleting them. Reverting application code is safe only after Telegram is disabled. Do not drop Telegram tables as the first rollback step.

A rejected Telegram credential on a catalogue delivery marks `telegram_config.status = error`. A webhook URL mismatch during verify does the same. Status `error` stops catalogue Telegram sends and roster callbacks until the configuration is verified or reconnected. An interrupted webhook registration leaves a reserved, disabled configuration; reconnect with the same bot token to repair it. Disconnect explicitly before switching bots. Mapping a group again replaces its previous active destination. Roster invitation sends can fall back to Slack or email when those destinations are available.

## Live verification

Live Telegram was not smoke-tested. No BotFather token or authorised test bot was used. Setup, linking, mapping, delivery, and roster callbacks were exercised with a mocked Telegram API. Do not treat this document as a live production sign-off.
