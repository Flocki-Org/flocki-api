# Church website

Run the main API first. Its normal startup applies revision 023 and creates three tables in the current schema. Nothing is published by migration. The existing church URL can seed a draft. Editors explicitly activate the hosted site or external URL.

## Access and publication

- Give editors `website.edit`. Give publishers both `website.edit` and `website.publish`. Superadmins already have both.
- Global `events.view` and `sermons.view` unlock the respective source pickers. The editor copies approved fields into editable public text. A ready sermon still needs explicit selection and publication. Deleting it or withdrawing readiness hides it. To refresh its text, remove and re-add it in the draft.
- Calendar selection includes the whole series. Live times, moves and cancellations use the church time zone (`FLOCKI_WEBSITE_TIMEZONE`, default Africa/Johannesburg). Results cover 180 days, up to 12 services and 30 events.
- Draft writes and publication use a revision check. Publishing stores a new snapshot. Restoring a prior version in the web app requires another save and publish. Unpublishing clears the live pointer. The latest 20 versions are listed. Stored snapshots and uploaded media are retained.
- Configure `FLOCKI_PUBLIC_ORIGIN` with the public web origin for future server-generated links. Use `src.app.website.service.website_url(db)` for the effective link. It returns None while offline or if the hosted origin is unset.
- Website uploads are re-encoded and stored through MediaService. Only website-owned IDs can be selected. Provision persistent media storage for production.

## Visitor API

The authenticated editor uses /website. Visitors use GET only.

| Path | Result |
| --- | --- |
| /website-api/website | Published site, visible pages and feeds |
| /website-api/website/images/{id} | A published website image |
| /website-api/services | Next services |
| /website-api/events | Upcoming events |
| /website-api/sermons | Approved sermon archive |

All visitor routes return 404 while offline or in external mode. Keep no-store responses out of shared caches, including at the edge.

By default the main app also serves the public router. For process isolation, deploy the same revision separately with `uvicorn src.app.website.public:app --host 0.0.0.0 --port "$PORT"`. Point the visitor service at the same schema and media, preferably with read-only credentials. Configure its allowed web origins via FLOCKI_CORS_ORIGINS. Run migrations on the main service only. Verify the visitor service before setting FLOCKI_SERVE_WEBSITE_API=false on the main service. Shared database and storage capacity still require monitoring.

The app assumes one church per configured schema. It never uses browser-supplied tenant headers to select a schema. Do not expose this deployment across unrelated churches until trusted tenant resolution is available.
