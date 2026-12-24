# Flocki API operations

## Docker

The root Compose file can start PostgreSQL, the API and the web app. Build the
two app images first: run `docker build -t flocki-api .` from the API repo and
`docker build -t flocki-web-app .` from the
[web repo](https://github.com/Flocki-Org/flocki-web-app).

Set `FLOCKI_API_DB_PASSWORD` in your shell or local `.env`, then run this from
the API repo:

```sh
docker compose up -d
```

An existing PostgreSQL volume still needs its existing password; Compose
does not rotate it. The web app is on port 3000 and the API is on port 8001.
For an empty database, put `FLOCKI_DEV_ADMIN_PASSWORD` in your shell or
local `.env` and pass it into the API container with an untracked
`docker-compose.local.yaml` override:

```yaml
services:
  flocki-api-dev:
    environment:
      FLOCKI_DEV_ADMIN_PASSWORD: ${FLOCKI_DEV_ADMIN_PASSWORD}
```

Start it with `docker compose -f docker-compose.yaml -f docker-compose.local.yaml up -d`.

## Render

- Use the database connection URL from Render's **Connect** menu as
  `FLOCKI_API_DATABASE_URL` or `DATABASE_URL`. Use the internal URL when the
  services share a region; otherwise use the external URL.
- Set a unique, privately generated `FLOCKI_SECRET_KEY` of at least 32 bytes.
  The API refuses to start on Render without it. Never use the dev admin setting
  in production.
- Set `FLOCKI_CORS_ORIGINS` to the JSON list of allowed web origins. The
  health check is `/healthz`. See [render.yaml](../render.yaml) for the
  API and database blueprint.
- If connecting without a URL, the component settings are
  `FLOCKI_API_DB_HOST`, `FLOCKI_API_DB_PORT`, `FLOCKI_API_DB_USER_NAME`,
  `FLOCKI_API_DB_PASSWORD` and `FLOCKI_API_DB_NAME`. A bare Render DB hostname
  that fails to resolve can be expanded using `FLOCKI_API_DB_RENDER_REGION`.
  `FLOCKI_API_DB_SSLMODE` sets TLS mode; Render hosts default to `require`.

The API applies versioned schema updates at startup and records them in
`schema_migrations`. Migration 011 needs permission to install `pg_trgm`.
Lyric indexing uses PostgreSQL, `pdftotext` and `prlimit` (included in the
Docker image). Keep `flocki_lyrics` out of any exposed Supabase schemas.

## Coverage

```sh
python -m pytest src/tests --cov --cov-report=term-missing --cov-report=html --cov-report=xml --cov-report=json
```

Open `htmlcov/index.html` for the browsable report. CI can read
`coverage.xml` or `coverage.json`. On GitHub, **Actions → Publish coverage
to Codecov → Run workflow** uploads coverage for `main` using OIDC. The
workflow is manual and the Codecov checks are informational.

## Tenant gateway and coordinated tenant rollout

The existing Cloudflare `flocki-gateway` Worker and Render API must have the
same high-entropy `FLOCKI_GATEWAY_SECRET`, stored as a Worker secret and a
Render environment variable (never frontend configuration). See
[the Worker](../workers/flocki-gateway/index.mjs) and
[API gateway middleware](../src/app/tenancy/middleware.py).
The Worker overwrites client `X-Flocki-Tenant` and `X-Flocki-Gateway-Secret`
headers, forwards credentials only to the fixed HTTPS API origin, strips
`/api` once, supports the old unprefixed browser-auth and website-api paths,
and does not cache API results or follow upstream redirects. Reserved host
labels are rejected. Valid church host labels go to the API; the authenticated
tenant registry (not a Worker allowlist) decides whether they exist and are
active, pending, suspended or archived. The only unauthenticated production
health endpoint is GET /healthz. Local development requires FLOCKI_DEV_TENANT
when not using a trusted tenant header.

Before deploying:
- Coordinate the new API, web bootstrap/same-origin API changes, and updated
  Worker. They are one rollout: install the existing Worker credential before
  API enforcement; keep unknown hosts disabled at the edge until registry-backed
  API isolation is deployed. Deploy the revised Worker after verifying the
  isolated API (existing CityChurch gateway routes are already available).
  Expect old browser sessions/links to be invalidated. Do not merge/release
  independent clients assuming the old direct Render origin can still work.
- Take a verified database backup and stage migration 056–058 against a copy.
  PostgreSQL 15+ is required (16 recommended). The migration connection must
  own the affected objects and be permitted to create restricted roles and grant
  membership (`flocki_runtime`, `flocki_control`). The managed DB owner's
  actual privileges must be verified before production migration. Application
  requests and workers switch to restricted roles transaction-locally; the
  registry and setup use separate control scope.
- Configure `FLOCKI_PROVISIONING_OPERATOR_SECRET` privately if issuing setup
  tokens through POST /internal/provisioning/tokens. Restrict/rate-limit this
  endpoint and public token exchange at the edge as appropriate. Do not put
  operator credentials in browser code.
- Existing Slack OAuth callback is a browser redirect; preserve the query if
  redirecting the old admin web host to the CityChurch host. Do not treat the
  Slack hostname as a tenant. The version-controlled Slack consumer calls the
  private gateway `SlackIngress` service binding, preserving the existing
  HMAC. It remains pilot-pinned (FLOCKI_SLACK_TENANT=citychurch); the API
  intentionally rejects inbound Slack delivery and email feedback until trusted
  workspace/relay-to-tenant resolution is implemented. Keep Slack inbound
  consumption disabled until that is ready rather than retrying rejected jobs.
  Do not enable it or send test queue messages as part of tenant deployment.

Verify GET /healthz stays public; unauthenticated direct origin calls fail;
CityChurch bootstrap, sign-in, and authenticated calls pass; pending setup
works and cannot access records; unknown and reserved hosts fail; distinct
churches cannot read or mutate each other's data (including workers and media).

### Tenant request performance

Tenant status is resolved directly from the registry on every request; there
is no positive status cache, so a suspension takes effect on the next lookup.
Registry reads use the restricted runtime role with no tenant scope. On the
sync psycopg2 driver, role selection, setting clears and the registry lookup
are ordered server-side in one parameterized query execution. Other drivers
use the ordinary restricted-session path.

Each request and background transaction installs its role and both local
settings together; commits require the next transaction to rebind. Pool
checkin still resets any persistent legacy role/settings and commits the
sanitization, batching the commands for psycopg2. ORM SELECTs apply a common
declarative tenant predicate; it propagates to eager and lazy loaders and a
marker prevents duplicate predicates. PostgreSQL row-level security remains
the isolation boundary, including raw SQL.

### Platform tenant provisioning

Once the API, web app and gateway changes have been deployed, open
`https://flocki.cloud/platform/tenants`. Enter an unused lowercase church
subdomain (or an existing pending one), the first administrator's email and
the platform operator key. Copy the generated message into a private channel
for that administrator. They open their own church hostname, enter the bound
email and one-time token (valid for 24 hours), and complete the setup wizard.
An active, suspended or archived tenant cannot be provisioned this way.

The operator key is the existing `FLOCKI_PROVISIONING_OPERATOR_SECRET` stored
in Render, not the gateway key or a church token. Use at least 32 characters
of high-entropy, URL-safe random text; keep it in a password manager. The page
takes it only at submission, clears it, and never writes it to local/session
storage, a URL, or frontend configuration. Never use a church account to
authenticate the platform operator or share the operator key with church staff.
The returned setup token is displayed once, stored by the API only as a hash,
and is not automatically emailed. The existing manual issuance endpoint remains.

**Rollout:** deploy the API first, then the web app. Set the operator environment
variable if absent, without exposing its value. Deploy the updated Worker while
preserving all secret and Slack bindings. Add the dedicated apex route
`flocki.cloud/*` to `flocki-gateway`, only after confirming the existing apex
site can be replaced by the trusted Flocki landing page. The apex must not
share an origin with unrelated or third-party website content on which a
platform credential would be unsafe; open the operator page in a fresh browser
profile after a hostname/origin ownership change. The wildcard church route
and dedicated Slack route remain unchanged. The apex routes only the exact
operator POST to the API, adds the gateway credential without any tenant
header, rejects cross-origin submissions, never forwards cookies, and sends
non-cached responses. All other tenant APIs are denied at the apex. Restrict
and rate-limit this operator endpoint at the edge as available; consider an
additional Cloudflare Access policy for the operator path. No new paid service
or per-church DNS configuration is required by the implementation.

Smoke-test the apex UI with no operator key (no token issued), verify direct
API calls and church-host calls cannot use the platform endpoint even with a
forged tenant header, and verify the existing church bootstrap endpoints.
Only issue real setup tokens at the operator's request.
