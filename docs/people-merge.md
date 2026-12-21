# Reviewed People merge

A superadmin picks two active People profiles, chooses which record survives, and chooses a value for every conflicting field. Matching values and one-sided values fill automatically. Confirming a stale review, or applying without a required choice, is rejected. The merge runs in one transaction and writes an audit event. It never deletes the other profile; it archives it and prevents restoring it as a separate profile.

## Preview

`POST /people/merge/preview`

```json
{ "survivor_id": 12, "archived_id": 34 }
```

The response includes a confirm `token`, both people's comparable values, and stable ids the confirm call can name:

- `fields`: profile fields, sensitive fields, and `exclude_from_member_maps`. Each item has `name`, `survivor`, `archived`, `conflict`, and the automatic `value` when there is no conflict.
- `emails`, `phones`, `addresses`, `photos`, `social_links`, `categories`, `service_types`: rows from both people, each with its row `id`.
- `custom_fields`: one item per field id, with each side's value row and whether the values conflict.
- `choices_required`: field names, custom field ids, social link types, and whether photos or a primary email, phone, or address must be chosen.
- `effects` and `blockers`.

A conflict is two non-blank values that differ. Blank versus a value is one-sided and fills automatically.

## Apply

`POST /people/merge`

```json
{
  "survivor_id": 12,
  "archived_id": 34,
  "token": "<preview token>",
  "choices": {
    "fields": { "first_name": "archived" },
    "custom_fields": { "7": "survivor" },
    "social_links": { "facebook": 18 },
    "primary_email_id": 5,
    "primary_phone_id": 9,
    "primary_address_id": 3,
    "photo_ids": [4, 11]
  }
}
```

Field and custom-field choices are `"survivor"` or `"archived"`. `primary_address_id` is the `people_addresses` row id. `photo_ids` are `people_images` row ids to keep on the survivor. Distinct emails, phones, and addresses from both people stay. When more than one remains, the caller must name which is primary. When both people have photos, the caller must name which photo rows to keep. A custom field present on both sides with different values keeps the chosen value.

Success returns `{ "person_id": <survivor_id>, "archived_person_id": <archived_id> }`.

## Related records and blockers

- Relationships, nonconflicting group memberships, categories, and service types can move. Identical memberships in the same group collapse; differing memberships and leadership assignments on the archived record must be reconciled first.
- Linked sign-in accounts, access roles on the archived record, linked home venues, household membership or leadership on the archived record, emergency contacts, and service, sermon or roster assignments are not transferred. The merge explains work that must happen first, rather than silently dropping references or changing permissions.
- For a profile linked to an import source, keep that imported profile so future imports continue to target it. Two imported IDs are not silently joined. Neither production records nor source imports are changed by review.
