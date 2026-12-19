-- Metadata creates these before the versioned migration runs.
ALTER TABLE access_ministry_policies ENABLE ROW LEVEL SECURITY;
ALTER TABLE access_ministry_bindings ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE access_ministry_policies, access_ministry_bindings FROM PUBLIC;
ALTER TABLE ministry_membership_requests ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE ministry_membership_requests FROM PUBLIC;
