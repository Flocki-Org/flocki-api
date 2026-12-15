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
