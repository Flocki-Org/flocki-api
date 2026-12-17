-- Only the Flocki API receives authenticated access requests.
ALTER TABLE domain_notification_access_requests ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE domain_notification_access_requests FROM PUBLIC;
