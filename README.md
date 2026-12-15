# Flocki API

[![codecov](https://codecov.io/github/Flocki-Org/flocki-api/graph/badge.svg?token=I0OZKG4WHL)](https://codecov.io/github/Flocki-Org/flocki-api)

This is the backend service for the Flocki church management system. 

## Run app locally
Ensure that you are setup with a Python 3.15 environment. 
It is recommended to use a virtual environment. To do this, run 
the following command inside this directory:
```
virtualenv venv
```

Activate the virtual environment via:
```
source venv/bin/activate
```

Install all the dependencies via:
```
pip3 install -r requirements.txt
```

Then, to run tests, run:
```
python -m pytest
```

Then, to run the app locally, set `FLOCKI_API_DATABASE_URL` to your PostgreSQL URL or set the database component variables below. There is no built-in database password. Run:
```
python main.py
```

## Test coverage

With the dependencies above installed, run this from the repository root:

```sh
python -m pytest src/tests --cov --cov-report=term-missing --cov-report=html --cov-report=xml --cov-report=json
```

This runs the full API test suite and measures application line and branch coverage
under `src/app`, including Python modules the tests never import. Tests and generated
reports are not part of the measured source. A failed test still fails the command.

- **Terminal:** File-by-file coverage with missing lines and branch transitions. The combined `Cover` column includes both lines and branches.
- **HTML:** Open `htmlcov/index.html` for a browsable report with highlighted missed lines.
- **XML:** `coverage.xml` is a Cobertura report suitable for CI tooling.
- **JSON:** `coverage.json` contains separate line and branch totals for automation.

Reports are ignored by Git. Plain `python -m pytest` still runs tests without instrumentation.

# Run with Docker
## Build docker image locally

To build a docker image, run the following:
```
docker build . -t flocki-api
```

## Run app in docker
After building the image, set `FLOCKI_API_DB_PASSWORD` in your shell or local `.env` to a unique development password, then start Compose. An existing Postgres volume needs its current password or a password rotation; Compose does not reset it. The API is exposed on port 8001:

```
docker compose up -d
```

Check that both the postgres and app containers are running. If they started up successfully you should be able to navigate to the
docs page using the link http://localhost:8001/docs.

# Deploy on Render

The API expects Postgres connection settings via environment variables.

**Recommended (Render-linked database):** set a single URL — either `DATABASE_URL` or `FLOCKI_API_DATABASE_URL` — to the connection string from the database **Connect** menu. Prefer the **Internal** URL when the web service and database are in the **same region**; otherwise use the **External** URL.

**Component settings (also supported):**

| Variable | Purpose |
| --- | --- |
| `FLOCKI_API_DB_HOST` | Hostname. Use the full External host (`dpg-….region-postgres.render.com`) if Internal DNS fails |
| `FLOCKI_API_DB_PORT` | Port (default `5432`) |
| `FLOCKI_API_DB_USER_NAME` | Database user |
| `FLOCKI_API_DB_PASSWORD` | Database password |
| `FLOCKI_API_DB_NAME` | Database name |
| `FLOCKI_API_DB_RENDER_REGION` | e.g. `oregon` — used to expand a bare Internal host (`dpg-…-a`) when it does not resolve |
| `FLOCKI_API_DB_SSLMODE` | Defaults to `require` for `*.render.com` hosts |

If deploy logs show `could not translate host name "dpg-…-a"`, the web service cannot resolve the Internal hostname (almost always a **region mismatch**). Fix by aligning regions, or switch the host/URL to the External connection string. A `render.yaml` Blueprint is included that places the web service and database in `oregon` together.

Health check path: `/healthz`.

# People, households and groups

People can be stored with a first name, a preferred name, or a last name. Further profile fields, extra email addresses, phone numbers, emergency contacts, categories, service types and custom field values are optional. `PUT /people/` and `PUT` or `PATCH /people/{id}` change only the fields present in the request.

Archiving (`POST /people/{id}/archive`) sets the lifecycle to archived and records the previous status. Restore puts the previous lifecycle back. People are not hard-deleted.

Households keep a required address and a designated leader. A person can belong to a household without leading it. `POST /households/{id}/members` adds a member, `DELETE /households/{id}/members/{person_id}` removes one, and the leader cannot be removed until another member is assigned with `PUT /households/{id}/leader`. Family links are stored once and returned in both directions from `GET /people/{id}/relationships`.

`GET /people` filters in the database. Useful reports live under `/people/upcoming-birthdays`, `/people/upcoming-anniversaries`, `/people/without-email`, `/people/without-mobile`, `/people/without-group` and `/people/inactive`. The older `/peope/with_birthday_before` and `/peope/with_anniversary_before` routes remain.

Categories (`/people/categories`), reference values (`/reference-data`), service types (`/service-types`) and custom fields (`/custom-fields`) are configurable. Custom field definitions apply to an entity type, so the same tables can later hold group fields. Deleting a custom field that already has values deactivates it.

Groups (`/groups`) have categories and memberships with configurable roles. A group's meeting schedule is an event series linked to it (`POST /events` with `group_id`); the older meeting columns stay in the database unused. `GET /people/{id}/groups` lists a person's groups. Deleting a group that still has memberships returns 409 unless `force=true`. Archive and restore are `POST /groups/{id}/archive` and `POST /groups/{id}/restore`.

Departments (`/departments`) are a parent/child tree. People and groups can be linked to a department without the department owning the group.

`POST /imports/elvanto` upserts people, categories, custom fields, households, groups, memberships and custom field values using `external_references`. The same external id updates the existing row. Unknown source fields are stored on the reference. Failures are listed by `GET /imports/errors`. There is no live Elvanto synchronisation.

Schema changes are applied on startup. Revision `001_people_groups_expansion` adds columns and indexes to existing tables and creates the new tables. Revision `002_events_services_dashboard` creates the events, order-of-service and dashboard tables. Neither drops existing data. Applied revisions are recorded in `schema_migrations`.

# Events, services and worship

Event types (`/events/types`) are configurable. Each has two flags: `has_order_of_service` (worship services) and `tracks_attendance` (ready for attendance later). Eight types are seeded on first start; deleting a type that is in use deactivates it.

An event is a series: once-off, weekly on chosen days, every N weeks, monthly on the nth weekday (several positions allowed, `-1` is the last), monthly on a date, or yearly, with an optional end date. `GET /events?start=&end=` returns the occurrences in a window (at most 400 days), filtered by `type_id` and `group_id`. An occurrence is addressed by its series and original date: `/events/occurrences/{series_id}/{YYYY-MM-DD}`. It is only stored once it differs from the series.

`PATCH` on an occurrence takes a `scope`: `this` overrides title, description, times, location or date for that day; `following` ends the series the day before and continues as a new series with the change; `all` changes the series and clears the same overrides on individual dates. Cancelled dates stay on the calendar with an optional reason (`POST .../cancel`, `POST .../restore`, or `POST /events/series/{id}/cancel-range`). `POST .../duplicate` copies a single date (or a whole series) to another date, which covers moveable feasts.

Worship services have an order of service. `PUT /events/series/{id}/template` sets the default items; `GET .../plan` shows the template until `PUT .../plan` saves a plan for that date with status `draft` or `final`. Items are songs from the library (with a key), readings, sermons, prayers, communion, offering, notices, baptism or custom, each with an optional person (from the directory or free text) and a duration that gives planned start times.

Song usage comes from saved plans on dates that were not cancelled: `GET /songs/usage`, `GET /song/{id}/usage` and a CCLI CSV at `GET /songs/ccli-report?start=&end=`. `GET /songs` takes `page`, `page_size` and `search`.

# Dashboard

`GET /dashboard/summary` returns people and group counts. `GET`, `PUT` and `DELETE /dashboard/layout` read, save and reset the signed-in staff member's widget order and visibility; unknown widgets are dropped and new ones are appended.

OpenAPI examples are on the request models at `/docs`.

### Sermon library

Revision 008 lifts saved service sermon rows into the private library without changing their running-order position, timing or notes. Templates remain templates; materialising a service creates its own sermon, not a shared reference to the template. Library-created records can be linked to one service; unlinking leaves the record in the library. The normal plan response never includes the outline or manuscript.

- The existing Flocki administrator is the only account that can read or edit private outlines and manuscripts or manage account permissions. No additional environment variables are required. Private content stays out of the service plan, printout and advert. Use a strong, unique password for the administrator account before entering sensitive notes.
- Invites use an exported PNG and caption. Marking a sermon ready never publishes a public page or sends a social post. The recording share option uses the supplied YouTube link. Facebook Page connection and the public listening archive are not part of this release.

### Private song lyric search

Authenticated callers can use `GET /songs?search_scope=combined&search=...&sort_by=relevance`.
The library searches song details and lyrics together, keeping filters and column
sorts. Exact codes and titles rank ahead of lyric matches; older API clients keep
their existing metadata-only search unless they request a lyric-enabled scope. Unquoted
queries match word forms, a small curated set of related words, and likely typos;
quoted queries match a literal sequence of normalized words. Only song metadata
is returned, never lyric text. The existing song-details search is unchanged.

Migration 011 enables PostgreSQL's `pg_trgm` extension (the deploy role must be
allowed to install it) and creates GIN full-text/trigram indexes. The raw
lyric index lives in the private `flocki_lyrics` schema with row-level security
and no Data API policies. Do not add this schema to Supabase’s exposed schemas. The application
backfills and reindexes from its existing storage in batches of at most eight
sheets, one parser at a time and a 30-second pause between batches. There is no
additional service or OCR. New/replaced sheets become searchable after indexing;
an old version stops matching as soon as it is replaced. Indexed files must be
of type LYRICS and have a text layer. Each extraction is bounded to 2 MiB,
16 pages, a 96 MiB parser address-space limit, and eight seconds of parsing.
Unparseable or scanned files remain searchable by song details only. Storage
read failures are retried after an hour without blocking other songs. Local
non-Docker developers need `pdftotext` and `prlimit` to run the indexer.

## Access-management release

Flocki grants permissions to roles and roles to the existing Person linked to
each account. Roster groups are not roles. The API resolves current grants from
PostgreSQL for each request and validates the signed session-backed access token.
No access list or personal profile fields are embedded in the JWT.

Before production merge, verify that the active legacy admin account is the
intended owner, that its password is unique and no longer the legacy demo
password, and that Render has a privately generated `FLOCKI_SECRET_KEY` of at
least 32 bytes. Do not copy secrets into PRs or chat. Startup refuses the retired
checked-in signing fallback and never creates a demo admin on Render.
The first startup links the verified existing admin if needed, then grants its
Person Superadmin. It never reassigns roles by email on future startups.

Roll out API first and verify the migration and an admin sign-in, then the Web
change. Existing browser sessions require signing in again. Verify custom/ordinary
accounts cannot access the role editor, personal directory, unrelated services,
private sermon notes or unauthorized downloads. Keep the auth cutover coordinated;
rolling back to a build without permission enforcement would remove these protections.
No invitation is emailed automatically.

For an isolated local database only, set `FLOCKI_DEV_ADMIN_PASSWORD` to a new
demo password to create the local fixture. Existing admin credentials are never
overwritten by startup.

### Cross-module lookups in the service planner

Permission to edit a service does not grant permission to browse another
module. The occurrence-scoped planning routes expose only the people and group
picker fields, song candidates and planning indicators. Template use is a
separate permission from template-library access. Chart readiness returns types
and keys, never the file record; actual booklet downloads check the service and
the separate booklet permission. The People, Groups, Worship and Template
libraries retain their own authorization.

The Service Leader starter role explicitly grants read-only Song Library access.
This is independent of the planner pickers and does not grant sheet files,
library editing, usage reporting or directory access.

## Publishing coverage to Codecov

Once this workflow is on `main`, open **Actions → Publish coverage to Codecov →
Run workflow** and select `main`. The workflow does not start on pushes
or pull requests. It uses GitHub OIDC, so no Codecov upload secret is needed.
Codecov project and patch checks are informational. A manual upload run still
fails if the tests fail or Codecov rejects the report.
