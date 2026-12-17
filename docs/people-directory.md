# People directory views and export

Directory access (`people.view`) lets staff save private views for their own account. A view stores the search, filters and selected columns, not a snapshot of matching people. It never grants new permissions. Each account can save up to 50 views.

CSV requires both `people.view` and the separate global `people.export` permission. Superadmins already have both; grant export explicitly to other trusted staff who need it. The default Church Office role can browse but does not gain bulk download automatically.

CSV downloads all current matches up to 20,000 rows, not just the visible page or selected rows. Larger exports require more filters. Only the supported directory columns are exported: names, lifecycle and membership status, primary email/phone, registration date and categories. Addresses, emergency contacts and pastoral fields are never included. Imported users, permissions and notes are handled separately from the directory export.
