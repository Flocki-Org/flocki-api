# Flocki Slack (single-church pilot)

Flocki writes outgoing tasks, notifications, comments and service-plan messages to its database in the same transaction as the change. The API polls every 30 seconds while running. It claims a job with a lease, commits, rechecks that the work is still current, then sends without holding the database session. Transient errors retry with exponential backoff from three minutes, jitter, and Slack's longer Retry-After, and the job is marked failed after eight unsuccessful attempts. A known successful send to one destination isn't repeated when a different destination fails. Delivery is not exactly-once: an ambiguous network failure can still leave Slack's side of a send unconfirmed, and a later retry may duplicate that message.

The Worker and its queue only handle inbound Slack events and buttons. Render Free sleeps without inbound traffic; outgoing jobs remain in the database and resume when the API starts again. No separate cron, Worker trigger, or paid plan is required.

## Configuration

- API: configure FLOCKI_SLACK_KEY (Fernet), FLOCKI_SLACK_CLIENT_ID, FLOCKI_SLACK_CLIENT_SECRET, FLOCKI_SLACK_REDIRECT, FLOCKI_SLACK_WEB_ORIGIN and FLOCKI_SLACK_CONSUMER_KEY. Use the exact OAuth redirect registered in Slack.
- Worker: bind the existing flocki-slack-jobs and flocki-slack-failed queues and configure SLACK_SECRET and CONSUMER_KEY. Keep the webhook hostname, TLS, firewall and rate limit. Bind GATEWAY to the flocki-gateway Worker’s named SlackIngress entrypoint. The service binding forwards only the signed delivery request using the gateway's secret and configured pilot tenant; it is not a public route. Slack uses `https://slack.flocki.cloud/flocki-slack/v1/events` (private channel `message.groups`) and `https://slack.flocki.cloud/flocki-slack/v1/actions` (interactivity).

**Tenant migration:** keep inbound processing disabled until the API can resolve a verified Slack workspace to its tenant. The tenant-isolated API rejects inbound callbacks and email feedback by design. The private relay remains a pilot binding, not workspace isolation.

## Rollout from the old queue

1. Deploy the API first. Existing pending and queued outbound rows are picked up by the database poller; old Worker callbacks for those jobs are acknowledged without delivering a duplicate.
2. Verify a new outgoing message and confirm inbound events and button actions still work. Deploy the inbound-only Worker. Keep both existing queue bindings; don't purge either queue.
3. Remove the old `/flocki-slack/v1/enqueue` path from the hostname allowlist and rate limit, then remove only the unused `PRODUCER_KEY` Worker secret and `FLOCKI_SLACK_PRODUCER_KEY` API setting. Keep the two consumer keys and Slack signing secret untouched.

Test the Worker with `node --test index.test.mjs` and run the API Slack and People Flow tests before rollout.
