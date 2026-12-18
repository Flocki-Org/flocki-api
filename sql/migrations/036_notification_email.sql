-- Base.metadata creates the template table before applying revisions.
ALTER TABLE notification_email_templates ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE notification_email_templates FROM PUBLIC;
ALTER TABLE domain_notification_rules ADD COLUMN IF NOT EXISTS template_id INTEGER REFERENCES notification_email_templates(id);
