# Elvanto People import

Use the authenticated `POST /imports/elvanto` API with a JSON bundle: put
Elvanto's People records in `people` and their category definitions in
`categories`. The same endpoint still accepts Flocki's normalized bundle
and optional household, group, membership and custom-field rows. Extract the
rows from the exports or API responses; the importer does not sign in to Elvanto
or read a CSV file itself.

- People match on source + external ID, not name or email. Reuse the same
  source and IDs for every page and retry.
- The primary source category is retained by external ID and attached to the
  Flocki person. Re-importing a changed category does not replace a person's
  unrelated Flocki tags. A missing category definition is reported; supply it
  and re-submit the person to resolve the mapping.
- Native People fields include contact details, home and postal addresses,
  profile dates, volunteer status, and archived status. Elvanto's contact flag
  and account state are separately retained as source data; they are not
  membership or login state. Imported admin and permission data never grants
  an account or permissions. Credential and check-in code fields are discarded.
- Where possible, a shared family ID and its unique Primary Contact create or
  link a household; typed family roles link against that contact, not another
  child or spouse. Include the primary contact and their home address in the
  initial family batch, or provide a normalized household with that ID and an
  address. Some incomplete or conflicting household data needs review; the
  importer does not guess a primary contact, a home, or a move to another
  household. Omission from a partial batch does not remove a member.
- The response returns row counts, errors and warnings. Review the warnings
  before cutover: unknown field names, source-only fields, unmapped categories,
  and unresolved families are reported without repeating their values.
  For a custom value that needs to work in Flocki, supply a field definition
  and an explicit `custom_field_values` record. Giving, check-in, People Flows,
  and automated account provisioning are outside this import.

Rehearse with synthetic records first. Submit the same bundle twice; the
second run should update existing records, with no new people, duplicate
households, or repeated relationships. Confirm the warning list and check a
few people, categories, contacts and addresses in the directory. The HTTP
regressions in `src/tests/imports/test_elvanto_people.py` cover these cases.

See the [Elvanto People API fields](https://www.elvanto.com/api/people-fields/)
and [family roles](https://help.elvanto.com/hc/en-us/articles/7481201498903-Working-With-and-Editing-Families).
