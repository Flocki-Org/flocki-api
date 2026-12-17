# Reviewed People merge

A superadmin picks two active People profiles and explicitly chooses which to keep. Review shows differing basic values, fields that will be filled from the duplicate, and the effect on related records. Confirming a stale review is rejected. The merge runs in one transaction and writes an audit event. It never deletes the duplicate profile; it archives it and prevents restoring it as a separate profile.

- The chosen profile keeps its nonblank basic values and its existing primary contacts and photo. Distinct contacts and safe related records transfer. Redundant collection entries and differing custom-field values stay on the archive. The stricter member-map exclusion wins.
- Relationships, nonconflicting group memberships and profile metadata can move. Identical memberships in the same group collapse; differing memberships and leadership assignments on the duplicate must be reconciled first.
- Linked sign-in accounts, duplicate access grants, linked home venues, household memberships, emergency contacts, sensitive profile data, and service, sermon or roster assignments are not transferred by this action. The merge explains work that must happen first, rather than silently dropping references or changing permissions.
- For a profile linked to an import source, keep that imported profile so future imports continue to target it. Two imported IDs are not silently joined. Neither production records nor source imports are changed by review.
