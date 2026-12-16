# Church website

Run the main API first. Its normal startup applies revisions 023 and 024 in the current schema. Nothing is published by migration. The existing church URL can seed a draft. Editors explicitly activate the hosted site or external URL.

## Access and publication

- Give editors `website.edit`. Give publishers both `website.edit` and `website.publish`. Superadmins already have both.
- Global `events.view` and `sermons.view` unlock the Visit service and sermon pickers respectively. The editor copies approved fields into editable public text. A ready sermon still needs explicit selection and publication. Deleting it or withdrawing readiness hides it. To refresh its text, remove and re-add it in the draft.
- Visit displays the normal hours of selected recurring services. The dated service feed stays separate, with up to 12 dates over 180 days, and can reflect one-off changes. New service selections require an event type with an order of service.
- Enable the Events page in Website → Calendar and publish the window (1–12 months). It runs from today through the same day next month by default, clamped to month end in the church time zone (`FLOCKI_WEBSITE_TIMEZONE`, default Africa/Johannesburg).
- Event editors control public visibility on each event or series. Saving updates the live feed immediately. Only the series title, date, time and dedicated public details appear. Show immediately bypasses the upper date limit and clears when visibility is switched off. Each series contributes its next available date after moves and cancellations.
- Existing events start private. Manual event selections and their images in older publications are ignored. Review and opt in each event before relying on the new feed. Deploy the API migration before updating the visitor service and web app.
- Draft writes and publication use a revision check. Publishing stores a new snapshot. Restoring a prior version in the web app requires another save and publish. Unpublishing clears the live pointer. The latest 20 versions are listed. Stored snapshots and uploaded media are retained.
- Configure `FLOCKI_PUBLIC_ORIGIN` with the public web origin for future server-generated links. Use `src.app.website.service.website_url(db)` for the effective link. It returns None while offline or if the hosted origin is unset.
- Website uploads are re-encoded and stored through MediaService. Only website-owned IDs can be selected. Provision persistent media storage for production.

## Visitor API

The authenticated editor uses /website. Visitors use GET only.

| Path | Result |
| --- | --- |
| /website-api/website | Published site, visible pages and feeds (including regular service hours) |
| /website-api/website/images/{id} | A published website image |
| /website-api/services | Next services |
| /website-api/events | Upcoming events |
| /website-api/sermons | Approved sermon archive |

All visitor routes return 404 while offline or in external mode. Keep no-store responses out of shared caches, including at the edge.

By default the main app also serves the public router. For process isolation, deploy the same revision separately with `uvicorn src.app.website.public:app --host 0.0.0.0 --port "$PORT"`. Point the visitor service at the same schema and media, preferably with read-only credentials. Configure its allowed web origins via FLOCKI_CORS_ORIGINS. Run migrations on the main service only. Verify the visitor service before setting FLOCKI_SERVE_WEBSITE_API=false on the main service. Shared database and storage capacity still require monitoring.

The app assumes one church per configured schema. It never uses browser-supplied tenant headers to select a schema. Do not expose this deployment across unrelated churches until trusted tenant resolution is available.
