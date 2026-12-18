-- Migration 0003: alert lifecycle, alert history, notifications (Phase 7).
--
-- The alerts table is rebuilt because SQLite cannot relax NOT NULL constraints in place:
-- drone-safety alerts have no zone or activity classification.

CREATE TABLE alerts_v3 (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES properties(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'activity',
    zone_id TEXT REFERENCES monitoring_zones(id) ON DELETE CASCADE,
    classification_id TEXT REFERENCES activity_classifications(id) ON DELETE CASCADE,
    activity_event_id TEXT,
    drone_id TEXT,
    mission_id TEXT,
    dedup_key TEXT NOT NULL,
    classification TEXT,
    priority TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    confidence REAL NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    reason TEXT NOT NULL,
    recommended_action TEXT NOT NULL,
    evidence_refs TEXT NOT NULL DEFAULT '[]',
    telemetry_snapshot TEXT NOT NULL DEFAULT '{}',
    occurrence_count INTEGER NOT NULL DEFAULT 1,
    escalation_level INTEGER NOT NULL DEFAULT 0,
    acknowledged_by TEXT,
    resolved_by TEXT,
    resolution_note TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    escalated_at TEXT,
    resolved_at TEXT
);

INSERT INTO alerts_v3 (
    id, property_id, source, zone_id, classification_id, dedup_key, classification, priority,
    status, confidence, title, description, reason, recommended_action, evidence_refs,
    telemetry_snapshot, acknowledged_by, created_at, updated_at, last_seen_at, resolved_at
)
SELECT
    id, property_id, 'activity', zone_id, classification_id, dedup_key, classification, priority,
    status, confidence, title, description, reason, recommended_action, evidence_refs,
    telemetry_snapshot, acknowledged_by, created_at, created_at, created_at, resolved_at
FROM alerts;

DROP TABLE alerts;
ALTER TABLE alerts_v3 RENAME TO alerts;

CREATE INDEX ix_alerts_prop_status_time ON alerts(property_id, status, created_at);
CREATE INDEX ix_alerts_dedup_key ON alerts(property_id, dedup_key, status);

CREATE TABLE alert_events (
    id TEXT PRIMARY KEY,
    alert_id TEXT NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    property_id TEXT NOT NULL,
    time TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX ix_alert_events_alert_time ON alert_events(alert_id, time);

CREATE TABLE notification_preferences (
    id TEXT PRIMARY KEY,
    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    property_id TEXT,
    channel TEXT NOT NULL,
    target TEXT,
    min_priority TEXT NOT NULL DEFAULT 'LOW',
    notify_on_escalation INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);
CREATE INDEX ix_notif_prefs_user ON notification_preferences(user_id);

CREATE TABLE notifications (
    id TEXT PRIMARY KEY,
    alert_id TEXT NOT NULL REFERENCES alerts(id) ON DELETE CASCADE,
    property_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    channel TEXT NOT NULL,
    target TEXT,
    trigger TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    status TEXT NOT NULL,
    error TEXT,
    created_at TEXT NOT NULL,
    read_at TEXT
);
CREATE INDEX ix_notifications_user_time ON notifications(user_id, created_at);
