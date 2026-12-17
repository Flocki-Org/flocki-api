-- Flocki accesses the registry through the API, not Supabase's public REST roles.
ALTER TABLE domain_event_types ENABLE ROW LEVEL SECURITY;
ALTER TABLE domain_events ENABLE ROW LEVEL SECURITY;
ALTER TABLE domain_notification_rules ENABLE ROW LEVEL SECURITY;
ALTER TABLE domain_notification_deliveries ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON TABLE domain_event_types, domain_events, domain_notification_rules, domain_notification_deliveries FROM PUBLIC;
