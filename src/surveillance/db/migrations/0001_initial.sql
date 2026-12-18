-- Migration 0001: initial schema (Phases 2-5).
-- Simple, standard SQL tables with foreign keys and indexes.

PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS properties (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    boundary_geojson TEXT NOT NULL,
    timezone TEXT NOT NULL DEFAULT 'UTC',
    retention_days INTEGER NOT NULL DEFAULT 30,
    schedule_config TEXT NOT NULL DEFAULT '{}',
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS monitoring_zones (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    zone_type TEXT NOT NULL DEFAULT 'general',
    polygon_geojson TEXT NOT NULL,
    monitored_classes TEXT NOT NULL DEFAULT '[]',
    rules_config TEXT NOT NULL DEFAULT '{}',
    privacy_mask_geojson TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_zones_property_id ON monitoring_zones(property_id);

CREATE TABLE IF NOT EXISTS drones (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    callsign TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT 'Simulated-Quad-v1',
    adapter_type TEXT NOT NULL DEFAULT 'simulated',
    capabilities TEXT NOT NULL DEFAULT '{}',
    status TEXT NOT NULL DEFAULT 'idle',
    home_lat REAL NOT NULL,
    home_lon REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_drones_property_id ON drones(property_id);

CREATE TABLE IF NOT EXISTS patrol_missions (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    drone_id TEXT NOT NULL REFERENCES drones(id) ON DELETE CASCADE,
    zone_ids TEXT NOT NULL DEFAULT '[]',
    trigger_type TEXT NOT NULL DEFAULT 'scheduled',
    waypoints TEXT NOT NULL DEFAULT '[]',
    altitude_m REAL NOT NULL DEFAULT 25.0,
    speed_mps REAL NOT NULL DEFAULT 5.0,
    status TEXT NOT NULL DEFAULT 'planned',
    safety_approved INTEGER NOT NULL DEFAULT 0,
    started_at TEXT,
    ended_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_missions_property_status ON patrol_missions(property_id, status);

CREATE TABLE IF NOT EXISTS drone_telemetry (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time TEXT NOT NULL,
    drone_id TEXT NOT NULL REFERENCES drones(id) ON DELETE CASCADE,
    mission_id TEXT,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    altitude_m REAL NOT NULL,
    speed_mps REAL NOT NULL,
    heading_deg REAL NOT NULL,
    battery_pct REAL NOT NULL,
    est_remaining_sec INTEGER NOT NULL,
    flight_duration_sec INTEGER NOT NULL DEFAULT 0,
    camera_ok INTEGER NOT NULL DEFAULT 1,
    connectivity_ok INTEGER NOT NULL DEFAULT 1,
    gps_fix INTEGER NOT NULL DEFAULT 1,
    charging_state TEXT NOT NULL DEFAULT 'discharging',
    docking_state TEXT NOT NULL DEFAULT 'undocked',
    warnings TEXT NOT NULL DEFAULT '[]',
    extra TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_telemetry_drone_time ON drone_telemetry(drone_id, time);

CREATE TABLE IF NOT EXISTS media_assets (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    zone_id TEXT,
    drone_id TEXT,
    mission_id TEXT,
    camera_id TEXT NOT NULL DEFAULT 'main_cam',
    media_type TEXT NOT NULL,
    storage_uri TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT,
    lat REAL,
    lon REAL,
    altitude_m REAL,
    privacy_masked INTEGER NOT NULL DEFAULT 1,
    processing_status TEXT NOT NULL DEFAULT 'pending',
    retention_until TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_media_property_time ON media_assets(property_id, start_time);

CREATE TABLE IF NOT EXISTS detected_objects (
    id TEXT PRIMARY KEY,
    media_asset_id TEXT NOT NULL REFERENCES media_assets(id) ON DELETE CASCADE,
    frame_timestamp TEXT NOT NULL,
    track_id TEXT NOT NULL,
    object_class TEXT NOT NULL,
    confidence REAL NOT NULL,
    bbox TEXT NOT NULL,
    approx_gps TEXT,
    ocr_telemetry TEXT,
    ocr_source TEXT,
    ocr_confidence REAL
);
CREATE INDEX IF NOT EXISTS ix_detected_media_time ON detected_objects(media_asset_id, frame_timestamp);

CREATE TABLE IF NOT EXISTS activity_events (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    zone_id TEXT NOT NULL REFERENCES monitoring_zones(id) ON DELETE CASCADE,
    mission_id TEXT,
    track_id TEXT NOT NULL,
    object_class TEXT NOT NULL,
    activity_type TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    duration_sec REAL NOT NULL,
    direction_deg REAL,
    evidence_media_ids TEXT NOT NULL DEFAULT '[]',
    confidence REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_activity_prop_zone_time ON activity_events(property_id, zone_id, start_time);

CREATE TABLE IF NOT EXISTS activity_classifications (
    id TEXT PRIMARY KEY,
    activity_event_id TEXT NOT NULL REFERENCES activity_events(id) ON DELETE CASCADE,
    classification TEXT NOT NULL,
    confidence REAL NOT NULL,
    explanation TEXT NOT NULL,
    supporting_factors TEXT NOT NULL DEFAULT '{}',
    human_verified INTEGER NOT NULL DEFAULT 0,
    human_override_label TEXT,
    verified_by TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_class_event_id ON activity_classifications(activity_event_id);

CREATE TABLE IF NOT EXISTS historical_baselines (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    zone_id TEXT NOT NULL REFERENCES monitoring_zones(id) ON DELETE CASCADE,
    window_type TEXT NOT NULL,
    hour_of_day INTEGER NOT NULL,
    day_of_week INTEGER,
    object_class TEXT NOT NULL,
    mean_count REAL NOT NULL DEFAULT 0.0,
    std_count REAL NOT NULL DEFAULT 0.0,
    mean_dwell_sec REAL NOT NULL DEFAULT 0.0,
    std_dwell_sec REAL NOT NULL DEFAULT 0.0,
    sample_size INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS alerts (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    zone_id TEXT NOT NULL REFERENCES monitoring_zones(id) ON DELETE CASCADE,
    classification_id TEXT NOT NULL REFERENCES activity_classifications(id) ON DELETE CASCADE,
    dedup_key TEXT NOT NULL,
    classification TEXT NOT NULL,
    priority TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    confidence REAL NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    reason TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    evidence_refs TEXT NOT NULL DEFAULT '[]',
    telemetry_snapshot TEXT NOT NULL DEFAULT '{}',
    acknowledged_by TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_alerts_prop_status_time ON alerts(property_id, status, created_at);
CREATE INDEX IF NOT EXISTS ix_alerts_dedup_key ON alerts(dedup_key);

CREATE TABLE IF NOT EXISTS users (
    id TEXT PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'viewer',
    property_ids TEXT NOT NULL DEFAULT '[]',
    is_active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id TEXT PRIMARY KEY,
    actor_id TEXT NOT NULL,
    action TEXT NOT NULL,
    resource_type TEXT NOT NULL,
    resource_id TEXT NOT NULL,
    property_id TEXT,
    details TEXT NOT NULL DEFAULT '{}',
    timestamp TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_prop_time ON audit_logs(property_id, timestamp);

CREATE TABLE IF NOT EXISTS vector_documents (
    doc_id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL,
    zone_id TEXT,
    timestamp_epoch INTEGER NOT NULL,
    text TEXT NOT NULL,
    metadata TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_vec_property_id ON vector_documents(property_id);
