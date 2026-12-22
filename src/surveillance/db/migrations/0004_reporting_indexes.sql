-- Phase 8: indexes for property-wide time-range reporting queries.
CREATE INDEX IF NOT EXISTS ix_activity_prop_time ON activity_events(property_id, start_time);
CREATE INDEX IF NOT EXISTS ix_class_event_created ON activity_classifications(activity_event_id, created_at);
CREATE INDEX IF NOT EXISTS ix_alerts_prop_created ON alerts(property_id, created_at);
CREATE INDEX IF NOT EXISTS ix_missions_prop_created ON patrol_missions(property_id, created_at);
