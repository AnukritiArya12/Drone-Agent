-- Migration 0002: patrol mission progress, approval, and recovery tracking (Phase 6).

ALTER TABLE patrol_missions ADD COLUMN completed_waypoints INTEGER NOT NULL DEFAULT 0;
ALTER TABLE patrol_missions ADD COLUMN interruption_reason TEXT;
ALTER TABLE patrol_missions ADD COLUMN approved_by TEXT;
ALTER TABLE patrol_missions ADD COLUMN parent_mission_id TEXT REFERENCES patrol_missions(id);
ALTER TABLE patrol_missions ADD COLUMN plan_summary TEXT NOT NULL DEFAULT '{}';

CREATE INDEX IF NOT EXISTS ix_missions_drone_id ON patrol_missions(drone_id);
CREATE INDEX IF NOT EXISTS ix_telemetry_mission_time ON drone_telemetry(mission_id, time);
CREATE INDEX IF NOT EXISTS ix_activity_track_id ON activity_events(track_id);
CREATE INDEX IF NOT EXISTS ix_baseline_lookup
    ON historical_baselines(property_id, zone_id, window_type, hour_of_day, object_class);
