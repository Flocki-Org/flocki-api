-- Base.metadata creates the new invitation and reply table before revisions run.
ALTER TABLE ministry_duty_replies ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE ministry_duty_replies FROM PUBLIC;
