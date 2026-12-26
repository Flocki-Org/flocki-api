# Flocki API

[![codecov](https://codecov.io/github/Flocki-Org/flocki-api/graph/badge.svg?token=I0OZKG4WHL)](https://codecov.io/github/Flocki-Org/flocki-api)

Flocki helps churches plan services and organise ministries. This FastAPI and PostgreSQL backend serves the [Flocki web app](https://github.com/Flocki-Org/flocki-web-app).

- Service plans, reusable templates, a church calendar and ministry rosters
- Song and sermon libraries, music sheets and song booklets
- People, households and groups, with role-based access

## Run locally

Use Python 3.12 (the version used in CI) and a local PostgreSQL database. Create an empty development database, then set `FLOCKI_API_DATABASE_URL` to its connection URL. On an empty database, also set `FLOCKI_DEV_ADMIN_PASSWORD` to a development-only password. The API uses it to create `admin@flocki.org` on first startup.

```sh
python3.12 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
FLOCKI_APP_PORT=8001 python main.py
```

The API docs are at [localhost:8001/docs](http://localhost:8001/docs). The web app uses that port by default.

## Checks

```sh
python -m pytest
```

See [operations](docs/operations.md) for Docker, Render and coverage, or [Opengrep](docs/opengrep.md) for static scans.
For new app events and delivery rules, see [domain notifications](docs/domain-notifications.md).

## Architecture

[Church organisation and software access](docs/organisation-and-access.md)

## Application monitoring (Sentry)

Set `SENTRY_DSN` in the server environment to enable monitoring; leave it unset
to disable it. Set `SENTRY_ENVIRONMENT` (defaults to development locally and
production on Render) and optionally `SENTRY_RELEASE` (defaults to
`RENDER_GIT_COMMIT` on Render). Traces are sampled at 100% in development and
10% elsewhere. Exceptions retain their class and stack, but not their messages,
request data, identity, breadcrumbs, or stack locals. Raw log forwarding,
metrics, and outbound trace propagation to third parties are disabled.
