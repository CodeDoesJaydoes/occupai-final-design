PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS rooms (
  room_id TEXT PRIMARY KEY, name TEXT NOT NULL, capacity INTEGER NOT NULL CHECK(capacity > 0)
);
CREATE TABLE IF NOT EXISTS doors (
  door_id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(room_id), name TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS devices (
  node_id TEXT PRIMARY KEY, door_id TEXT NOT NULL UNIQUE REFERENCES doors(door_id),
  token_hash TEXT NOT NULL, active INTEGER NOT NULL DEFAULT 1
);
CREATE TABLE IF NOT EXISTS sensor_configs (
  config_version TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES devices(node_id),
  parameters TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS door_events (
  event_id TEXT PRIMARY KEY, node_id TEXT NOT NULL REFERENCES devices(node_id),
  door_id TEXT NOT NULL REFERENCES doors(door_id), boot_id TEXT NOT NULL,
  sequence INTEGER NOT NULL CHECK(sequence > 0), direction TEXT NOT NULL CHECK(direction IN ('ENTER','EXIT')),
  delta INTEGER NOT NULL CHECK(delta IN (-1,1)), payload TEXT NOT NULL,
  server_received_at_utc TEXT NOT NULL,
  UNIQUE(node_id, boot_id, sequence)
);
CREATE INDEX IF NOT EXISTS events_door ON door_events(door_id);
CREATE TABLE IF NOT EXISTS device_health (
  node_id TEXT PRIMARY KEY REFERENCES devices(node_id), observed_at TEXT NOT NULL,
  state TEXT NOT NULL, firmware_version TEXT NOT NULL, diagnostics TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sensor_health_baselines (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  node_id TEXT NOT NULL REFERENCES devices(node_id),
  established_at TEXT NOT NULL,
  quality_epoch TEXT NOT NULL,
  lost_events INTEGER NOT NULL CHECK(lost_events >= 0),
  boot_sequences TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS health_baselines_node ON sensor_health_baselines(node_id, id);
CREATE TABLE IF NOT EXISTS reconciliations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT NOT NULL REFERENCES rooms(room_id),
  previous_count INTEGER, new_count INTEGER NOT NULL CHECK(new_count >= 0),
  event_watermark INTEGER NOT NULL, reason TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sensor_controls (
  node_id TEXT PRIMARY KEY REFERENCES devices(node_id), request_id TEXT NOT NULL UNIQUE,
  resolution INTEGER NOT NULL CHECK(resolution IN (16,64)),
  status TEXT NOT NULL CHECK(status IN ('pending','applied','failed','expired')),
  requested_at TEXT NOT NULL, expires_at TEXT NOT NULL, completed_at TEXT, error TEXT
);
CREATE TABLE IF NOT EXISTS room_resets (
  request_id TEXT PRIMARY KEY, room_id TEXT NOT NULL REFERENCES rooms(room_id),
  reconciliation_id INTEGER NOT NULL REFERENCES reconciliations(id),
  event_watermark INTEGER NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS reviewed_crossings (
  id INTEGER PRIMARY KEY AUTOINCREMENT, room_id TEXT NOT NULL REFERENCES rooms(room_id),
  issue_id TEXT NOT NULL, direction TEXT NOT NULL CHECK(direction IN ('ENTER','EXIT')),
  delta INTEGER NOT NULL CHECK(delta IN (-1,1)), reviewed_by TEXT NOT NULL,
  note TEXT NOT NULL, evidence_time TEXT NOT NULL, created_at TEXT NOT NULL,
  event_watermark INTEGER NOT NULL, previous_count INTEGER NOT NULL, new_count INTEGER NOT NULL,
  UNIQUE(room_id,issue_id)
);
PRAGMA user_version = 1;
