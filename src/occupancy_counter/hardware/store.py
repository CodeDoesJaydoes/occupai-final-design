"""Transactional event ledger and rebuildable doorway-only occupancy state."""
from __future__ import annotations

import hashlib
import hmac
import json
import math
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo


COUNT_RESET_TIMEZONE = ZoneInfo("Africa/Johannesburg")
COUNT_PROJECTION_POLICY = "bounded-crossings-v1"


class APIError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def text_field(data, key, maximum=128):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > maximum:
        raise APIError(f"{key} must be a nonempty string of at most {maximum} characters.")
    return value


def integer(data, key, minimum=0, maximum=2**63-1):
    value = data.get(key)
    if type(value) is not int or not minimum <= value <= maximum:
        raise APIError(f"{key} must be an integer in [{minimum}, {maximum}].")
    return value


class ClosingConnection(sqlite3.Connection):
    def __exit__(self, *args):
        try:
            return super().__exit__(*args)
        finally:
            self.close()


class Store:
    def __init__(self, path: Path, credentials: dict):
        self.path = path
        self.credentials = credentials
        path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise RuntimeError(f"Unsupported database version: {version}")
            db.executescript(Path(__file__).with_name("schema.sql").read_text())
            if 'reviewed_watermark' not in {r['name'] for r in db.execute('PRAGMA table_info(reconciliations)')}:
                db.execute('ALTER TABLE reconciliations ADD COLUMN reviewed_watermark INTEGER NOT NULL DEFAULT 0')
            db.execute("INSERT OR IGNORE INTO rooms VALUES ('room-1','Test room',100)")
            for node, info in credentials["devices"].items():
                db.execute("INSERT OR IGNORE INTO doors VALUES (?, 'room-1', ?)", (info["door_id"], info["door_id"]))
                db.execute("INSERT INTO devices(node_id,door_id,token_hash) VALUES (?,?,?) "
                           "ON CONFLICT(node_id) DO UPDATE SET token_hash=excluded.token_hash",
                           (node, info["door_id"], hashlib.sha256(info["token"].encode()).hexdigest()))
            from .quality import create_schema
            create_schema(db)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=10, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def authenticate(self, authorization, admin=False):
        token = authorization.removeprefix("Bearer ") if authorization.startswith("Bearer ") else ""
        if token and hmac.compare_digest(token, self.credentials["admin_token"]):
            return "admin"
        if not admin and token:
            digest = hashlib.sha256(token.encode()).hexdigest()
            with self.connect() as db:
                for row in db.execute("SELECT node_id,token_hash FROM devices WHERE active=1"):
                    if hmac.compare_digest(digest, row["token_hash"]):
                        return row["node_id"]
        raise APIError("A valid bearer token is required.", 401)

    def device(self, db, node_id, identity):
        if identity != node_id:
            raise APIError("Device credentials can only submit their own records.", 403)
        row = db.execute("SELECT * FROM devices WHERE node_id=? AND active=1", (node_id,)).fetchone()
        if row is None:
            raise APIError("Unknown or inactive device.", 403)
        return row

    def configuration(self, data, identity):
        node = text_field(data, "node_id")
        version = text_field(data, "config_version")
        parameters = data.get("parameters")
        if not isinstance(parameters, dict):
            raise APIError("parameters must be an object.")
        resolution = integer(parameters, "resolution", 16, 64)
        if resolution not in (16, 64):
            raise APIError("resolution must be 16 or 64.")
        integer(parameters, "frequency_hz", 1, 60 if resolution == 16 else 15)
        baseline = parameters.get("baseline_mm")
        if not isinstance(baseline, list) or len(baseline) != resolution or any(type(v) is not int or not 1 <= v <= 3500 for v in baseline):
            raise APIError("baseline_mm must contain one valid distance per zone.")
        blob = canonical(parameters)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.device(db, node, identity)
            old = db.execute("SELECT * FROM sensor_configs WHERE config_version=?", (version,)).fetchone()
            if old and (old["node_id"] != node or old["parameters"] != blob):
                raise APIError("Configuration versions are immutable.", 409)
            db.execute("INSERT OR IGNORE INTO sensor_configs VALUES (?,?,?,?)", (version, node, blob, utc_now()))
        return {"ok": True, "config_version": version}

    def ingest(self, data, identity):
        node, door = text_field(data, "node_id"), text_field(data, "door_id")
        for key in ("event_id", "boot_id"):
            try:
                uuid.UUID(text_field(data, key))
            except ValueError as exc:
                raise APIError(f"{key} must be a UUID.") from exc
        integer(data, "sequence", 1)
        start = integer(data, "crossing_started_monotonic_ms")
        end = integer(data, "crossing_ended_monotonic_ms")
        if end < start:
            raise APIError("Crossing end must be at or after its start.")
        direction = data.get("direction")
        if direction not in ("ENTER", "EXIT"):
            raise APIError("direction must be ENTER or EXIT.")
        confidence = data.get("confidence")
        if type(confidence) not in (int, float) or not math.isfinite(confidence) or not 0 <= confidence <= 1:
            raise APIError("confidence must be finite and in [0,1].")
        flags = data.get("quality_flags")
        if not isinstance(flags, list) or len(flags) > 8 or any(f not in ("TIME_UNSYNCED", "LOW_CONFIDENCE") for f in flags):
            raise APIError("quality_flags contains unsupported flags.")
        device_time = data.get("device_time_utc")
        if device_time is None:
            if "TIME_UNSYNCED" not in flags:
                raise APIError("Missing device time requires TIME_UNSYNCED.")
        else:
            try:
                parsed = datetime.fromisoformat(device_time.replace("Z", "+00:00"))
                if parsed.utcoffset() is None:
                    raise ValueError()
            except (AttributeError, ValueError, TypeError) as exc:
                raise APIError("device_time_utc must have a timezone.") from exc
        config = text_field(data, "sensor_config_version")
        text_field(data, "firmware_version")
        if data.get("payload_schema_version") != "1":
            raise APIError("Unsupported payload_schema_version.")
        blob = canonical(data)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            dev = self.device(db, node, identity)
            if dev["door_id"] != door:
                raise APIError("Device is not assigned to this door.", 403)
            if not db.execute("SELECT 1 FROM sensor_configs WHERE config_version=? AND node_id=?", (config, node)).fetchone():
                raise APIError("Upload this device's calibration configuration first.", 409)
            old = db.execute("SELECT * FROM door_events WHERE event_id=? OR (node_id=? AND boot_id=? AND sequence=?)",
                             (data["event_id"], node, data["boot_id"], data["sequence"])).fetchone()
            if old:
                if old["payload"] != blob:
                    raise APIError("Event identity was reused with different data.", 409)
                duplicate = True
            else:
                db.execute("INSERT INTO door_events VALUES (?,?,?,?,?,?,?,?,?)", (data["event_id"], node, door, data["boot_id"], data["sequence"], direction, 1 if direction == "ENTER" else -1, blob, utc_now()))
                duplicate = False
        return {"ok": True, "event_id": data["event_id"], "duplicate": duplicate}

    def heartbeat(self, data, identity):
        from .control import heartbeat_control
        from .quality import normalize, observe
        node = text_field(data, "node_id")
        state = data.get("state")
        if state not in ("ready", "uncalibrated", "calibrating", "sensor_error", "queue_full", "storage_error"):
            raise APIError("Unsupported device state.")
        firmware = text_field(data, "firmware_version")
        diagnostics = data.get("diagnostics", {})
        if not isinstance(diagnostics, dict):
            raise APIError("diagnostics must be an object.")
        quality = normalize(diagnostics.get("quality"))
        if quality is not None:
            diagnostics = diagnostics | {"quality": quality}
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self.device(db, node, identity)
            quality_ack = observe(db, node, quality, utc_now())
            db.execute("INSERT INTO device_health VALUES (?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET observed_at=excluded.observed_at,state=excluded.state,firmware_version=excluded.firmware_version,diagnostics=excluded.diagnostics", (node, utc_now(), state, firmware, canonical(diagnostics)))
            command = heartbeat_control(db, node, diagnostics)
        return {"ok": True, "sensor_control": command, "quality_ack": quality_ack}

    @staticmethod
    def health_baseline(db, node_id):
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sensor_health_baselines'").fetchone():
            return None
        return db.execute("SELECT * FROM sensor_health_baselines WHERE node_id=? ORDER BY id DESC LIMIT 1",
                          (node_id,)).fetchone()

    @staticmethod
    def has_sequence_gap(db, node_id, baseline):
        # Ignore acknowledged ranges only. A late delivery into an older range
        # can't hide a gap in the newer sequence numbers or on a new boot.
        cutoffs = baseline["boot_sequences"] if baseline else "{}"
        return db.execute(
            """SELECT 1 FROM door_events e
               LEFT JOIN json_each(?) b ON b.key=e.boot_id
               WHERE e.node_id=? AND e.sequence>COALESCE(b.value,0)
               GROUP BY e.boot_id,b.value
               HAVING COUNT(*)<>MAX(e.sequence)-COALESCE(b.value,0) LIMIT 1""",
            (cutoffs, node_id),
        ).fetchone() is not None

    def room_has_sequence_gap(self, db, room):
        nodes = db.execute("SELECT n.node_id FROM devices n JOIN doors d USING(door_id) WHERE d.room_id=?",
                           (room,))
        return any(self.has_sequence_gap(db, node, self.health_baseline(db, node)) for node, in nodes)

    def acknowledge_sensor_health(self, room):
        """Start a fresh health baseline after the operator clears historical flags."""
        from .quality import counting_quality_usable, normalize, reconcile_room
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            nodes = db.execute(
                """SELECT n.node_id,h.observed_at,h.state,h.diagnostics
                   FROM devices n JOIN doors d USING(door_id) LEFT JOIN device_health h USING(node_id)
                   WHERE d.room_id=? AND n.active=1""", (room,),
            ).fetchall()
            if not nodes:
                raise APIError("There are no active sensors for this room.", 404)
            now = utc_now()
            for node in nodes:
                diagnostics = json.loads(node["diagnostics"] or "{}")
                report = normalize(diagnostics.get("quality"))
                observed = node["observed_at"]
                age = (datetime.fromisoformat(now) - datetime.fromisoformat(observed)).total_seconds() if observed else None
                if (age is None or not 0 <= age <= 30 or node["state"] != "ready"
                        or diagnostics.get("sensor_ready") is not True or diagnostics.get("calibrated") is not True
                        or diagnostics.get("queued_events") != 0 or diagnostics.get("trace_recording")
                        or diagnostics.get("counter_state") != "ARMED" or not counting_quality_usable(report)):
                    raise APIError("Wait for a fresh, ready sensor with a clear doorway and an empty queue.", 409)
                boot_sequences = dict(db.execute(
                    "SELECT boot_id,MAX(sequence) FROM door_events WHERE node_id=? GROUP BY boot_id",
                    (node["node_id"],),
                ))
                db.execute(
                    """INSERT INTO sensor_health_baselines(node_id,established_at,quality_epoch,lost_events,boot_sequences)
                       VALUES (?,?,?,?,?)""",
                    (node["node_id"], now, report["epoch"], integer(diagnostics, "lost_events"), canonical(boot_sequences)),
                )
            reconcile_room(db, room, now)
        return now

    def reconcile(self, data):
        room = text_field(data, "room_id")
        count = integer(data, "count", 0)
        reason = text_field(data, "reason", 500)
        with self.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            found = db.execute("SELECT * FROM rooms WHERE room_id=?", (room,)).fetchone()
            if not found:
                raise APIError("Unknown room.", 404)
            if count > found["capacity"]:
                raise APIError("Count exceeds room capacity.")
            for health in db.execute("SELECT h.diagnostics FROM device_health h JOIN devices n USING(node_id) JOIN doors d USING(door_id) WHERE d.room_id=?", (room,)):
                diagnostics = json.loads(health["diagnostics"])
                if diagnostics.get("queued_events", 0):
                    raise APIError("Wait for buffered events to drain before setting a verified count.", 409)
            if self.room_has_sequence_gap(db, room):
                raise APIError("Resolve missing event sequences before reconciliation.", 409)
            previous = self.room_state(db, found)["count"]
            from .quality import reconcile_room
            reconcile_room(db, room, utc_now())
            watermark = db.execute("SELECT COALESCE(MAX(rowid),0) FROM door_events").fetchone()[0]
            db.execute("INSERT INTO reconciliations(room_id,previous_count,new_count,event_watermark,reason,created_at) VALUES (?,?,?,?,?,?)", (room, previous, count, watermark, reason, utc_now()))
            db.execute('UPDATE reconciliations SET reviewed_watermark=(SELECT COALESCE(MAX(id),0) FROM reviewed_crossings) WHERE id=last_insert_rowid()')
        return {"ok": True, "room_id": room, "count": count}

    def reset_room(self, data):
        """Start a zero-count session without deleting events or quality evidence.

        A request ID makes retries safe even if new crossings arrive meanwhile.
        """
        if set(data) != {'room_id', 'request_id'}:
            raise APIError('Use room_id and request_id for a room reset.')
        room = text_field(data, 'room_id')
        try:
            request_id = str(uuid.UUID(data['request_id']))
        except (ValueError, TypeError, AttributeError):
            raise APIError('A valid reset request ID is required.') from None
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            previous_reset = db.execute('SELECT * FROM room_resets WHERE request_id=?', (request_id,)).fetchone()
            if previous_reset:
                if previous_reset['room_id'] != room:
                    raise APIError('Reset request belongs to another room.', 409)
                return dict(ok=True, room_id=room, request_id=request_id,
                            reset_at=previous_reset['created_at'], duplicate=True)
            found = db.execute('SELECT * FROM rooms WHERE room_id=?', (room,)).fetchone()
            if not found:
                raise APIError('Unknown room.', 404)
            for health in db.execute('SELECT h.diagnostics FROM device_health h JOIN devices n USING(node_id) JOIN doors d USING(door_id) WHERE d.room_id=?', (room,)):
                diagnostics = json.loads(health['diagnostics'])
                if diagnostics.get('queued_events', 0) or diagnostics.get('trace_recording'):
                    raise APIError('Stop recording and wait for buffered events to drain before resetting.', 409)
            if self.room_has_sequence_gap(db, room):
                raise APIError('Resolve missing event sequences before resetting.', 409)
            before = self.room_state(db, found)['count']
            watermark = db.execute('SELECT COALESCE(MAX(rowid),0) FROM door_events').fetchone()[0]
            at = utc_now()
            cursor = db.execute('INSERT INTO reconciliations(room_id,previous_count,new_count,event_watermark,reason,created_at) VALUES (?,?,0,?,?,?)',
                                (room, before, watermark, 'Operator reset: occupancy, entries and exits start at zero', at))
            db.execute('INSERT INTO room_resets VALUES (?,?,?,?,?)', (request_id, room, cursor.lastrowid, watermark, at))
            db.execute('UPDATE reconciliations SET reviewed_watermark=(SELECT COALESCE(MAX(id),0) FROM reviewed_crossings) WHERE id=?', (cursor.lastrowid,))
        return dict(ok=True, room_id=room, request_id=request_id, reset_at=at, duplicate=False)

    def room_state(self, db, room, *, day_start=None, day_end=None):
        # The dashboard's daily projection keeps the event ledger intact. A new
        # day starts at zero; a manual starting count applies only on that day.
        correction_period = " AND created_at>=? AND created_at<?" if day_start else ""
        event_period = " AND e.server_received_at_utc>=? AND e.server_received_at_utc<?" if day_start else ""
        period_args = (day_start, day_end) if day_start else ()
        correction = db.execute(
            "SELECT * FROM reconciliations WHERE room_id=?" + correction_period + " ORDER BY id DESC LIMIT 1",
            (room["room_id"], *period_args),
        ).fetchone()
        watermark = correction["event_watermark"] if correction else 0
        raw = correction["new_count"] if correction else 0 if day_start else None
        count = max(0, min(room["capacity"], raw)) if raw is not None else None
        adjustments = int(count != raw) if raw is not None else 0
        if raw is not None:
            changes = [(r['rowid'], 0, 0, r['delta']) for r in db.execute(
                "SELECT e.rowid,e.delta FROM door_events e JOIN doors d USING(door_id) "
                "WHERE d.room_id=? AND e.rowid>?" + event_period + " ORDER BY e.rowid",
                (room["room_id"], watermark, *period_args),
            )]
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='reviewed_crossings'").fetchone():
                reviewed_watermark = correction['reviewed_watermark'] if correction and 'reviewed_watermark' in correction.keys() else 0
                period = ' AND created_at>=? AND created_at<?' if day_start else ''
                changes.extend((r['event_watermark'], 1, r['id'], r['delta']) for r in db.execute(
                    'SELECT * FROM reviewed_crossings WHERE room_id=? AND id>?' + period,
                    (room['room_id'], reviewed_watermark, *period_args)))
            for _, _, _, delta in sorted(changes):
                raw += delta
                requested = count + delta
                count = max(0, min(room["capacity"], requested))
                adjustments += count != requested
        flags = [] if correction or day_start else ["INITIAL_COUNT_REQUIRED"]
        if adjustments:
            flags.append("COUNT_OUT_OF_BOUNDS")
        # Every unique received ENTER/EXIT updates the visible projection once.
        # An EXIT at zero must not create a hidden debt for the next ENTER.
        # Keep the signed balance and boundary warnings as independent audit data.
        return {"room_id": room["room_id"], "name": room["name"], "capacity": room["capacity"], "count": count, "raw_balance": raw, "quality_flags": flags, "source": "doorway_events", "last_reconciliation": dict(correction) if correction else None,
                "count_policy": COUNT_PROJECTION_POLICY, "boundary_adjustments": adjustments,
                "count_adjustment": count - raw if raw is not None else None}

    def state(self, *, daily=False):
        from .control import control_state
        from .quality import overview
        now = datetime.now(timezone.utc)
        day_start = day_end = None
        if daily:
            midnight = now.astimezone(COUNT_RESET_TIMEZONE).replace(hour=0, minute=0, second=0, microsecond=0)
            day_start = midnight.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            day_end = (midnight + timedelta(days=1)).astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with self.connect() as db:
            nodes = []
            for row in db.execute("SELECT n.node_id,n.door_id,d.room_id,d.name AS door_name,h.observed_at,h.state,h.firmware_version,h.diagnostics FROM devices n JOIN doors d USING(door_id) LEFT JOIN device_health h USING(node_id) WHERE n.active=1 ORDER BY n.node_id"):
                item = dict(row)
                age = (now - datetime.fromisoformat(row["observed_at"].replace("Z", "+00:00"))).total_seconds() if row["observed_at"] else None
                item["online"] = age is not None and age <= 30
                item["age_seconds"] = round(age, 1) if age is not None else None
                item["diagnostics"] = json.loads(item["diagnostics"]) if item["diagnostics"] else {}
                item["sensor_quality"] = overview(db, item["node_id"], item["diagnostics"])
                item["mode_control"] = control_state(db, item["node_id"])
                baseline = self.health_baseline(db, row["node_id"])
                item["sequence_gap"] = self.has_sequence_gap(db, row["node_id"], baseline)
                monitor = item["sensor_quality"]["monitor"]
                loss = item["diagnostics"].get("lost_events")
                if baseline and monitor and monitor["epoch"] == baseline["quality_epoch"] and type(loss) is int:
                    item["diagnostics"]["lifetime_lost_events"] = loss
                    if loss >= baseline["lost_events"]:
                        item["diagnostics"]["lost_events"] = loss - baseline["lost_events"]
                nodes.append(item)
            rooms = [self.room_state(db, row, day_start=day_start, day_end=day_end)
                     for row in db.execute("SELECT * FROM rooms")]
            for room in rooms:
                event_period = " AND e.server_received_at_utc>=? AND e.server_received_at_utc<?" if daily else ""
                # Older read-only ledgers remain readable before receiver migration.
                has_resets = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='room_resets'").fetchone()
                reset = db.execute(
                    'SELECT * FROM room_resets WHERE room_id=?' +
                    (' AND created_at>=? AND created_at<?' if daily else '') +
                    ' ORDER BY reconciliation_id DESC LIMIT 1',
                    (room['room_id'], day_start, day_end) if daily else (room['room_id'],),
                ).fetchone() if has_resets else None
                reset_watermark = reset['event_watermark'] if reset else 0
                totals = db.execute(
                    "SELECT COALESCE(SUM(e.direction='ENTER'),0), COALESCE(SUM(e.direction='EXIT'),0) "
                    "FROM door_events e JOIN doors d USING(door_id) WHERE d.room_id=? AND e.rowid>?" + event_period,
                    (room["room_id"], reset_watermark, day_start, day_end) if daily else (room["room_id"], reset_watermark),
                ).fetchone()
                room["entries"], room["exits"] = totals
                if db.execute("SELECT 1 FROM sqlite_master WHERE name='reviewed_crossings'").fetchone():
                    reviewed_start = db.execute('SELECT reviewed_watermark FROM reconciliations WHERE id=?',
                                                (reset['reconciliation_id'],)).fetchone()[0] if reset else 0
                    period = ' AND created_at>=? AND created_at<?' if daily else ''
                    manual = db.execute("SELECT COALESCE(SUM(direction='ENTER'),0),COALESCE(SUM(direction='EXIT'),0) FROM reviewed_crossings WHERE room_id=? AND id>?" + period,
                                        (room['room_id'], reviewed_start, day_start, day_end) if daily else (room['room_id'], reviewed_start)).fetchone()
                    room['entries'] += manual[0]; room['exits'] += manual[1]
                if daily:
                    room.update(counting_day=midnight.date().isoformat(),
                                count_reset_at_utc=day_start,
                                count_reset_timezone=str(COUNT_RESET_TIMEZONE),
                                count_basis="reconciliation" if room["last_reconciliation"] else "daily_reset")
                if reset:
                    room['count_reset_at_utc'] = reset['created_at']
                    room['count_basis'] = 'manual_reset' if room['last_reconciliation'] and room['last_reconciliation']['id'] == reset['reconciliation_id'] else 'reconciliation'
                for node in nodes:
                    if node["room_id"] != room["room_id"]:
                        continue
                    if not node["online"]:
                        room["quality_flags"].append(f"NODE_OFFLINE:{node['node_id']}")
                    elif node["state"] != "ready":
                        room["quality_flags"].append(f"NODE_FAULT:{node['node_id']}:{node['state']}")
                    if node["sequence_gap"]:
                        room["quality_flags"].append(f"SEQUENCE_GAP:{node['node_id']}")
                    if node["diagnostics"].get("lost_events", 0):
                        room["quality_flags"].append(f"LOST_EVENTS:{node['node_id']}")
                    if node["diagnostics"].get("counting_validated") is False:
                        room["quality_flags"].append(f"COUNTING_UNVALIDATED:{node['node_id']}")
                    if node["sensor_quality"]["uncertain"]:
                        room["quality_flags"].append(f"POSSIBLE_MISSED_CROSSINGS:{node['node_id']}")
                    monitor = node["sensor_quality"]["monitor"]
                    if node["online"] and monitor and monitor["state"] != "normal":
                        room["quality_flags"].append(f"SENSOR_QUALITY:{node['node_id']}:{monitor['state']}")
                room["status"] = "uncertain" if room["quality_flags"] else "ready"
            events = [json.loads(row["payload"]) | {"server_received_at_utc": row["server_received_at_utc"]} for row in db.execute("SELECT * FROM door_events ORDER BY rowid DESC LIMIT 50")]
            total = db.execute("SELECT COUNT(*) FROM door_events").fetchone()[0]
            doors = [dict(row) for row in db.execute("SELECT door_id,room_id,name FROM doors")]
        return {"server_time_utc": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"), "rooms": rooms, "devices": nodes, "doors": doors, "events": events, "total_events": total, "ai_training": "paused", "heartbeat_stale_seconds": 30}


class ReadOnlyStore(Store):
    """Reuse ledger calculations without provisioning devices or changing records."""

    def __init__(self, path: Path):
        self.path = path.resolve()

    def connect(self):
        db = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True, timeout=1,
                             factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        try:
            if db.execute("PRAGMA user_version").fetchone()[0] != 1:
                raise sqlite3.DatabaseError("Unsupported sensor ledger schema")
            # All state queries share one consistent snapshot during concurrent ingestion.
            db.execute("BEGIN")
            return db
        except Exception:
            db.close()
            raise
