"""Append-only numeric observations and versioned, offline fitting exports.

This consumes existing snapshots; it never starts a camera, receiver or model.
Legacy analytics history is intentionally not imported as timestamped new data.
"""
from datetime import datetime, timezone
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import re
import sqlite3
import threading
import time
import uuid
import zipfile

from occupancy_counter.hardware.store import ClosingConnection
from .schedule import CONFIRMED_SCHEDULE, in_window, schedule_label, validate_schedule
from .reviews import adjudicate, load_reviews

STEP = 1800
FIELDS = ("interval_start_utc", "interval_end_utc", "mean_people", "covered_seconds",
          "available_at_utc", "room_id", "source", "measurement_regime_id",
          "configuration_version", "session_ids", "quality_ok")


def finite(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def name(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 256


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def timestamp(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("Missing timestamp offset.")
    return parsed.timestamp()


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def checksum(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def quality_messages(flags):
    """Explain stored quality flags without changing their acceptance status."""
    messages = []
    rules = (
        (("PHYSICAL_COUNTING_UNVALIDATED", "COUNTING_UNVALIDATED:"), "Verify doorway counts against independent manual observations."),
        (("POSSIBLE_MISSED_CROSSINGS:",), "Possible missed crossings need a physical recount and verified starting count."),
        (("SENSOR_QUALITY:",), "Sensor coverage was degraded during these readings."),
        (("ACTIVE_SENSOR_CONFIG_UNCONFIRMED",), "The active sensor configuration was not reported."),
        (("COUNT_OUT_OF_BOUNDS",), "The doorway balance was outside the room capacity."),
        (("SEQUENCE_GAP:", "LOST_EVENTS:"), "Missing doorway events need review."),
        (("NODE_FAULT:", "NODE_OFFLINE:"), "The doorway node was unavailable or reporting a fault."),
        (("MODEL_IDENTITY_UNAVAILABLE",), "The camera model identity was unavailable."),
    )
    for prefixes, message in rules:
        if any(flag.startswith(prefixes) for flag in flags):
            messages.append(message)
    if flags and not messages:
        messages.append("Recorded counts are marked uncertain; review the source before forecasting.")
    return messages


def atomic_json(path, value):
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, indent=2, allow_nan=False) + "\n")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def camera_candidate(camera, now):
    packet = camera.get('collection_observation')
    if isinstance(packet, dict):
        observed, available = packet.get('observed_at_unix'), packet.get('available_at_unix')
        if not (finite(observed) and finite(available) and 0 <= observed <= available <= now):
            return None, 'room-1', 'Camera observation timestamp is invalid or in the future.'
        camera = dict(camera, **{key: packet.get(key) for key in ('settings', 'started_at', 'occupancy', 'frame_index')},
                      frame_age_seconds=now - observed)
    settings = camera.get("settings")
    room = settings.get("room_id", "room-1") if isinstance(settings, dict) else "room-1"
    if camera.get("status") != "running":
        return None, room, "Camera paused; start it when you are ready to collect real observations."
    age, count, frame = camera.get("frame_age_seconds"), camera.get("occupancy"), camera.get("frame_index")
    if not (finite(age) and 0 <= age <= 5 and finite(count) and count >= 0
            and type(frame) is int and frame > 0 and name(room)):
        return None, room, "Waiting for a fresh, valid camera count."
    session = camera.get("started_at")
    if not name(session) or not isinstance(settings, dict):
        return None, room, "Camera session metadata is missing."
    keys = ("model_id", "room_id", "camera_source", "camera_index", "camera_label", "device",
            "imgsz", "confidence", "iou", "max_det", "ignore_regions")
    identity = camera.get("model_identity")
    model_known = (isinstance(identity, dict) and isinstance(identity.get("sha256"), str)
                   and re.fullmatch(r"[a-f0-9]{64}", identity["sha256"]) is not None)
    config = {"settings": {key: settings.get(key) for key in keys},
              "model": identity if model_known else None,
              "target": "camera_visible_smoothed_people",
              "smoothing_window_frames": camera.get("smoothing_window_frames"),
              'timestamp_basis': packet.get('timestamp_basis') if isinstance(packet, dict) else 'inferred_from_snapshot_age',
              'frame_geometry': packet.get('frame_geometry') if isinstance(packet, dict) else None,
              "pipeline_version": "tablepulse-numeric-history-v1"}
    flags = [] if model_known else ["MODEL_IDENTITY_UNAVAILABLE"]
    return {"room": room, "source": "ai", "session": session, "config": config,
            "observed": now - age, "ingested": now, "count": float(count),
            "observation_key": f"frame:{frame}", "flags": flags}, room, "Recording fresh camera counts."


def sensor_candidates(sensors, now):
    candidates, states = [], []
    for room in sensors.get("rooms", []):
        room_id = room.get("room_id")
        if not name(room_id):
            continue
        nodes = [node for node in sensors.get("devices", []) if node.get("room_id") == room_id]
        fresh = sensors.get("receiver_online") is True and nodes and all(
            node.get("online") is True and finite(node.get("age_seconds"))
            and 0 <= node["age_seconds"] <= 30 for node in nodes)
        count = room.get("count")
        if not fresh or not finite(count) or count < 0:
            states.append((room_id, "Waiting for a fresh doorway ledger estimate."))
            continue
        session = room.get("ledger_session")
        try:
            observed = timestamp(sensors["server_time_utc"])
        except (KeyError, TypeError, ValueError, OverflowError):
            observed = None
        if not name(session) or observed is None or not now - 5 <= observed <= now:
            states.append((room_id, "Doorway timestamp or starting-count provenance is missing."))
            continue
        details = []
        flags = list(room.get("quality_flags", []))[:32]
        if room.get("status") != "ready":
            flags.append("LEDGER_UNCERTAIN")
        for node in sorted(nodes, key=lambda n: n.get("node_id", "")):
            diagnostics = node.get("diagnostics", {})
            # Installed firmware reports config_version in heartbeat diagnostics.
            active_config = diagnostics.get("sensor_config_version") or diagnostics.get("config_version")
            if not name(active_config):
                flags.append("ACTIVE_SENSOR_CONFIG_UNCONFIRMED")
            if diagnostics.get("counting_validated") is not True and not (node.get("counting_confirmation") or {}).get("confirmed"):
                flags.append("PHYSICAL_COUNTING_UNVALIDATED")
            details.append({"node_id": node.get("node_id"), "door_id": node.get("door_id"),
                            "firmware_version": node.get("firmware_version"),
                            "sensor_config_version": active_config,
                            "resolution": diagnostics.get("resolution"),
                            "frequency_hz": diagnostics.get("frequency_hz")})
            if (node.get("counting_confirmation") or {}).get("confirmed"):
                details[-1]["operator_counting_confirmation_id"] = node["counting_confirmation"]["confirmation_id"]
        candidates.append({"room": room_id, "source": "sensor", "session": session,
                           "config": {"nodes": details, "target": "doorway_ledger_estimate",
                                      "pipeline_version": "tablepulse-numeric-history-v1"},
                           "observed": observed, "ingested": now, "count": float(count),
                           "observation_key": "ledger:" + sensors["server_time_utc"],
                           "flags": sorted(set(str(f)[:128] for f in flags))})
        states.append((room_id, "Recording doorway estimates; physical source review remains separate."))
    return candidates, states


class CollectionHistory:
    def __init__(self, root):
        self.root = Path(root)
        self.path = self.root / "data/analytics/forecast.sqlite3"
        self.exports = self.root / "data/analytics/forecast_exports"
        config = self.root / "config/forecast_collection.json"
        self.schedule = validate_schedule(json.loads(config.read_text())["operating_schedule"]
                                          if config.exists() else CONFIRMED_SCHEDULE)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS streams(
                    stream_id TEXT PRIMARY KEY,room TEXT NOT NULL,source TEXT NOT NULL,
                    session TEXT NOT NULL,configuration_version TEXT NOT NULL,
                    configuration_json TEXT NOT NULL,created_at REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS observations(
                    id INTEGER PRIMARY KEY,stream_id TEXT NOT NULL REFERENCES streams(stream_id),
                    slot INTEGER NOT NULL,observed_at REAL NOT NULL,ingested_at REAL NOT NULL,
                    count REAL NOT NULL,quality_ok INTEGER NOT NULL,quality_flags TEXT NOT NULL,
                    observation_key TEXT NOT NULL,UNIQUE(stream_id,slot),UNIQUE(stream_id,observation_key));
                CREATE INDEX IF NOT EXISTS observation_time ON observations(observed_at);
                CREATE TRIGGER IF NOT EXISTS observations_no_update BEFORE UPDATE ON observations
                    BEGIN SELECT RAISE(ABORT,'Numeric history is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS observations_no_delete BEFORE DELETE ON observations
                    BEGIN SELECT RAISE(ABORT,'Numeric history is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS streams_no_update BEFORE UPDATE ON streams
                    BEGIN SELECT RAISE(ABORT,'Stream provenance is immutable'); END;
            """)
        self.last_tick = None
        self.last_error = None
        self.export_error = None
        self.states = {}
        self._lock = threading.RLock()
        self._export_thread = None
        self._last_export_attempt = 0
        self._export_lock = threading.Lock()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def record(self, camera, sensors, now=None):
        now = time.time() if now is None else now
        if not finite(now) or now < 5:
            raise ValueError("Require a valid collection timestamp.")
        stamp(now)
        candidate, room, reason = camera_candidate(camera, now)
        candidates, states = sensor_candidates(sensors, now)
        if candidate:
            candidates.append(candidate)
        with self.connect() as db:
            for row in candidates:
                version = checksum(row["config"])
                stream_id = checksum([row["room"], row["source"], row["session"], version])[:24]
                db.execute("INSERT OR IGNORE INTO streams VALUES (?,?,?,?,?,?,?)",
                           (stream_id, row["room"], row["source"], row["session"], version,
                            encoded(row["config"]), now))
                db.execute("INSERT OR IGNORE INTO observations(stream_id,slot,observed_at,ingested_at,count,quality_ok,quality_flags,observation_key) VALUES (?,?,?,?,?,?,?,?)",
                           (stream_id, int(row["observed"] // 5), row["observed"], now, row["count"],
                            int(not row["flags"]), encoded(row["flags"]), row["observation_key"]))
        with self._lock:
            self.last_tick = now
            self.last_error = None
            if name(room):
                self.states[(room, "ai")] = reason
            for room_id, message in states:
                self.states[(room_id, "sensor")] = message

    def latest(self):
        path = self.exports / "latest.json"
        return json.loads(path.read_text()) if path.exists() else None

    def maybe_export(self, now=None):
        now = time.time() if now is None else now
        with self._lock:
            if self._export_thread and self._export_thread.is_alive():
                return
            if now - self._last_export_attempt < 60:
                return
            self._last_export_attempt = now
            thread = threading.Thread(target=self._export_background, args=(now,),
                                      name="tablepulse-history-export", daemon=True)
            self._export_thread = thread
            thread.start()

    def _export_background(self, now):
        try:
            self.export(now, only_changed=True)
            self.export_error = None
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            self.export_error = "History export interrupted; check local storage. Saved observations are retained."

    def stop(self):
        thread = self._export_thread
        if thread:
            thread.join(timeout=5)

    def export(self, now=None, *, only_changed=False):
        with self._export_lock:
            return self._export_locked(now, only_changed=only_changed)

    def _export_locked(self, now=None, *, only_changed=False):
        now = time.time() if now is None else now
        cutoff = int(now // STEP) * STEP
        reviews = load_reviews(self.root, now)
        review_digest = checksum(reviews)
        with self.connect() as db:
            db.execute("BEGIN")
            closed = db.execute("SELECT MAX(id),MAX(observed_at) FROM observations WHERE observed_at<? AND ingested_at<=?",
                                (cutoff, now)).fetchone()
            if closed[0] is None:
                return None
            previous = self.latest()
            reusable = bool(only_changed and previous and timestamp(previous['generated_at']) <= now
                            and previous.get('review_digest', checksum([])) == review_digest)
            if (reusable and closed[0] <= previous["last_closed_observation_id"]
                    and closed[1] < previous["interval_cutoff_unix"]):
                return previous
            previous_streams = {s['stream_id']: s for s in previous['streams']} if reusable else {}
            changed = None
            if reusable:
                changed = {r[0] for r in db.execute('SELECT DISTINCT stream_id FROM observations WHERE observed_at<? AND ingested_at<=? AND (id>? OR observed_at>=?)',
                           (cutoff, now, previous['last_closed_observation_id'], previous['interval_cutoff_unix']))}
            generation = datetime.fromtimestamp(now, timezone.utc).strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
            destination = self.exports / "snapshots" / generation
            destination.mkdir(parents=True, exist_ok=False)
            streams = [dict(s) for s in db.execute("SELECT s.* FROM streams s WHERE EXISTS(SELECT 1 FROM observations o WHERE o.stream_id=s.stream_id AND o.observed_at<? AND o.ingested_at<=?) ORDER BY s.created_at,s.stream_id", (cutoff, now))]
            files = []
            for stream in streams:
                if changed is not None and stream['stream_id'] not in changed and stream['stream_id'] in previous_streams:
                    files.append(previous_streams[stream['stream_id']])
                    continue
                folder = destination / stream["stream_id"]
                folder.mkdir()
                path = folder / "occupancy_bins.csv"
                query = db.execute("SELECT * FROM observations WHERE stream_id=? AND observed_at<? AND ingested_at<=? ORDER BY slot",
                                   (stream["stream_id"], cutoff, now))
                # A single stream's raw observations are consumed as a cursor, one bin at a time.
                first, current, rows = None, None, []
                statistics = {"bins": 0, "usable_bins": 0, "open_bins": 0, "usable_open_bins": 0}
                with path.open("w", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(FIELDS)
                    for observation in query:
                        bin_start = int(observation["slot"] // 360) * STEP
                        if first is None:
                            first = current = bin_start
                            if cutoff - first > 2 * 366 * 86400:
                                raise ValueError("Review exports spanning over two years.")
                        if bin_start != current:
                            self._write_bin(writer, stream, current, rows, statistics)
                            for gap in range(current + STEP, bin_start, STEP):
                                self._write_bin(writer, stream, gap, [], statistics)
                            current, rows = bin_start, []
                        rows.append(adjudicate(observation, reviews))
                    if rows:
                        self._write_bin(writer, stream, current, rows, statistics)
                provenance = {"data_kind": "real_occupancy", "target": "mean_people_present",
                    "availability_clock": "immutable_ingestion", "source_quality_verified": False,
                    "coverage_method": "distinct_5_second_slots", "aggregation_version": "tablepulse-halfhour-v1",
                    "measurement_regime_id": "unreviewed-" + stream["stream_id"],
                    "measurement_regime_description": "One recorded session/configuration; physical setup compatibility and source accuracy require review.",
                    "source_quality_evidence": "", "availability_provenance_evidence": "Append-only observations and operator reviews; aggregate availability=max(interval end, contributing ingestion times, applied review knowledge/receipt times).",
                    "stream_id": stream["stream_id"], "room_id": stream["room"], "source": stream["source"],
                    "session_ids": [stream["session"]], "configuration_version": stream["configuration_version"],
                    "configuration": json.loads(stream["configuration_json"]),
                    "operator_reviews": [r for r in reviews if stream['stream_id'] in r['data'].get('stream_ids', [])],
                    "quality_basis": "Original flags retained; explicit scoped operator reviews may accept advisory flags.",
                    "operating_schedule": self.schedule, "exported_at_utc": stamp(now),
                    "note": "Source review is not established by successful collection. Legacy readings excluded. No cross-session merge performed."}
                atomic_json(folder / "provenance.json", provenance)
                files.append({"stream_id": stream["stream_id"], "room_id": stream["room"], "source": stream["source"],
                              "session": stream["session"], "configuration_version": stream["configuration_version"],
                              "relative_folder": str(Path("snapshots") / generation / stream["stream_id"]),
                              'generated_at': stamp(now),
                              "csv_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), **statistics})
            manifest = {"schema_version": 1, "generated_at": stamp(now), "generation": generation,
                        "interval_cutoff_unix": cutoff, "last_closed_observation_id": closed[0],
                        "review_digest": review_digest,
                        "schedule": self.schedule, "streams": files, "fitted": False,
                        "source_quality_verified": False, "legacy_readings_imported": 0}
            atomic_json(destination / "manifest.json", manifest)
        current_latest = self.latest()
        if not current_latest or timestamp(current_latest["generated_at"]) <= now:
            atomic_json(self.exports / "latest.json", manifest)
        return manifest

    def _write_bin(self, writer, stream, start, rows, statistics):
        usable = [r for r in rows if dict(r).get('effective_quality_ok', r['quality_ok'])]
        coverage = len(usable) * 5
        values = [r["count"] for r in usable]
        maximum = max(values) if values else 0
        mean = maximum * (math.fsum(v / maximum for v in values) / len(values)) if maximum else (0 if values else "")
        available = max([start + STEP] + [dict(r).get('quality_available_at', r['ingested_at']) for r in rows])
        good = coverage >= 1440
        writer.writerow([stamp(start), stamp(start + STEP), mean, coverage, stamp(available),
                         stream["room"], stream["source"], stream.get('measurement_regime_id', "unreviewed-" + stream["stream_id"]),
                         stream["configuration_version"], stream["session"], int(good)])
        expected = in_window(start, self.schedule)
        statistics["bins"] += 1
        statistics["usable_bins"] += good
        statistics["open_bins"] += expected
        statistics["usable_open_bins"] += good and expected

    def summary(self, room, source, now=None):
        now = time.time() if now is None else now
        with self.connect() as db:
            row = db.execute("SELECT COUNT(*),SUM(o.quality_ok),MIN(o.observed_at),MAX(o.observed_at),COUNT(DISTINCT s.stream_id) FROM observations o JOIN streams s USING(stream_id) WHERE s.room=? AND s.source=?", (room, source)).fetchone()
            latest_observation = db.execute(
                "SELECT o.quality_flags FROM observations o JOIN streams s USING(stream_id) "
                "WHERE s.room=? AND s.source=? AND o.observed_at<=? AND o.ingested_at<=? "
                "ORDER BY o.observed_at DESC,o.id DESC LIMIT 1", (room, source, now, now)).fetchone()
            flagged = db.execute('SELECT o.* FROM observations o JOIN streams s USING(stream_id) '
                                 'WHERE s.room=? AND s.source=? AND o.quality_ok=0 AND o.observed_at<=? '
                                 'AND o.ingested_at<=?', (room, source, now, now)).fetchall()
        reviews = load_reviews(self.root, now, room, source)
        adjudicated=[adjudicate(r,reviews) for r in flagged]
        reviewed = sum(r['effective_quality_ok'] for r in adjudicated)
        automatic=sum(bool(r['automatic_review_id']) for r in adjudicated)
        rejected_good=0
        rejections=[r for r in reviews if r['data'].get('accepted') is False]
        if rejections:
            with self.connect() as db:
                good=db.execute('SELECT o.* FROM observations o JOIN streams s USING(stream_id) WHERE s.room=? AND s.source=? '
                                'AND o.quality_ok=1 AND o.observed_at>=? AND o.observed_at<? AND o.ingested_at<=?',
                                (room,source,min(r['valid_from'] for r in rejections),max(r['valid_to'] for r in rejections),now)).fetchall()
            rejected_good=sum(bool(adjudicate(r,reviews)['operator_rejection_id']) for r in good)
        flags = json.loads(latest_observation[0]) if latest_observation else []
        issues = quality_messages(flags)
        excluded = row[0] - (row[1] or 0)
        readiness = "Record compatible history, then review source accuracy and coverage for forecasting."
        if flags:
            readiness = " ".join(issues) + " Recording time alone does not resolve source-quality flags."
        if reviewed:
            readiness = (f'{reviewed-automatic} readings accepted by operator review; {automatic} automatically approved by technical checks. Original sensor flags remain in history. '
                         'Forecasts still require sufficient coverage in their target intervals.')
        latest = self.latest()
        exported = [s for s in (latest["streams"] if latest else []) if s["room_id"] == room and s["source"] == source]
        expected = sum(s["open_bins"] for s in exported)
        usable = sum(s["usable_open_bins"] for s in exported)
        last_tick_age = now - self.last_tick if self.last_tick is not None else None
        return {"status": "recording" if row[3] is not None and 0 <= now - row[3] <= 10 else "waiting",
                "message": self.last_error or self.states.get((room, source), "Waiting for fresh observations from this source."),
                "schedule": self.schedule, "schedule_label": schedule_label(self.schedule),
                "recorder_online": last_tick_age is not None and 0 <= last_tick_age <= 15,
                "observations": row[0], "technically_usable_observations": row[1] or 0,
                "excluded_observations": excluded - reviewed + rejected_good, "raw_excluded_observations": excluded,
                "operator_rejected_observations":rejected_good,
                "latest_quality_flags": flags, "quality_issues": issues,
                "operator_reviewed_observations": reviewed-automatic, "automatically_approved_observations":automatic,
                "usable_observations": (row[1] or 0) + reviewed - rejected_good,
                "first_observed_at": stamp(row[2]) if row[2] is not None else None,
                "last_observed_at": stamp(row[3]) if row[3] is not None else None,
                "separate_sessions_or_configurations": row[4], "usable_exported_half_hours": usable,
                "exported_open_half_hours": expected,
                "exported_open_coverage_percent": round(usable / expected * 100, 1) if expected else None,
                "latest_export_at": max(s.get('generated_at', latest['generated_at']) for s in exported) if exported else None,
                "export_available": bool(exported), "export_error": self.export_error,
                "fit_ready": False, "source_quality_verified": False,
                "readiness_reason": readiness,
                "legacy_history_included": False}

    def download(self, room, source):
        latest = self.latest()
        selected = [s for s in (latest["streams"] if latest else []) if s["room_id"] == room and s["source"] == source]
        if not selected:
            raise ValueError("No complete half-hour export is available for this source yet.")
        content = io.BytesIO()
        with zipfile.ZipFile(content, "w", zipfile.ZIP_DEFLATED) as archive:
            for stream in selected:
                if not re.fullmatch(r'[a-f0-9]{24}', stream['stream_id']):
                    raise ValueError("Invalid stored stream identifier.")
                folder = (self.exports / stream["relative_folder"]).resolve()
                if not folder.is_relative_to(self.exports.resolve()):
                    raise ValueError("Invalid stored export path.")
                for filename in ("occupancy_bins.csv", "provenance.json"):
                    path = (folder / filename).resolve()
                    if not path.is_relative_to(self.exports.resolve()):
                        raise ValueError("Invalid stored export file path.")
                    if filename.endswith(".csv") and hashlib.sha256(path.read_bytes()).hexdigest() != stream["csv_sha256"]:
                        raise ValueError("Stored export checksum failed; regenerate the snapshot.")
                    archive.write(path, f"{stream['stream_id']}/{filename}")
            archive.writestr("manifest.json", json.dumps(dict(latest, streams=selected), indent=2))
        return content.getvalue()

    def reviewed_slots(self, room, source, start, end, as_of):
        """Return explicitly accepted/rejected slots without changing raw rows."""
        reviews = load_reviews(self.root, as_of, room, source)
        if not reviews:
            return {}
        with self.connect() as db:
            rows = db.execute('SELECT o.* FROM observations o JOIN streams s USING(stream_id) '
                              'WHERE s.room=? AND s.source=? AND o.observed_at>=? AND o.observed_at<? '
                              'AND o.ingested_at<=?', (room, source, start, end, as_of)).fetchall()
        slots, counts = {}, {}
        for raw in rows:
            counts[raw['slot']] = counts.get(raw['slot'], 0) + 1
            row = adjudicate(raw, reviews)
            if row['operator_review_id'] or row['automatic_review_id'] or row['operator_rejection_id']:
                slots[row['slot']] = row
        # An overlapping collection stream cannot establish a unique reading.
        return {slot: row for slot, row in slots.items() if counts[slot] == 1}

    def prepare_reviewed_dataset(self, review, output, now=None):
        """Explicit reviewed session linking only; never changes raw rows or source acceptance."""
        keys = ('source_quality_evidence', 'compatibility_evidence', 'measurement_regime_description', 'measurement_regime_id')
        if (review.get('source_quality_verified') is not True or review.get('compatible_sessions_confirmed') is not True
                or not all(name(review.get(k)) for k in keys)):
            raise ValueError('A documented source-quality and compatible-session review is required.')
        selected = review.get('stream_ids')
        if (not isinstance(selected, list) or not 1 <= len(selected) <= 512 or len(set(selected)) != len(selected)
                or any(not isinstance(s, str) or not re.fullmatch(r'[a-f0-9]{24}', s) for s in selected)):
            raise ValueError('Select explicit distinct recorded stream IDs.')
        now = time.time() if now is None else now
        cutoff = int(now // STEP) * STEP
        placeholder = ','.join('?' for _ in selected)
        with self.connect() as db:
            db.execute('BEGIN')
            streams = [dict(s) for s in db.execute(f'SELECT * FROM streams WHERE stream_id IN ({placeholder})', selected)]
            if len(streams) != len(selected):
                raise ValueError('A selected stream does not exist.')
            if len({(s['room'], s['source'], s['configuration_version']) for s in streams}) != 1:
                raise ValueError('Reviewed linking still requires one room, source and identical configuration.')
            base = dict(streams[0], measurement_regime_id=review['measurement_regime_id'])
            query = db.execute(f'SELECT o.*,s.session FROM observations o JOIN streams s USING(stream_id) WHERE o.stream_id IN ({placeholder}) AND o.observed_at<? AND o.ingested_at<=? ORDER BY o.slot,o.id', [*selected, cutoff, now])
            output = Path(output)
            output.mkdir(parents=True, exist_ok=False)
            statistics = {'bins': 0, 'usable_bins': 0, 'open_bins': 0, 'usable_open_bins': 0}
            previous_slot, current, rows, last_id, first = None, None, [], 0, None
            with (output / 'occupancy_bins.csv').open('w', newline='') as handle:
                writer = csv.writer(handle)
                writer.writerow(FIELDS)
                for row in query:
                    if row['slot'] == previous_slot:
                        raise ValueError('Selected sessions overlap an observation slot; resolve this before linking.')
                    previous_slot = row['slot']
                    start = row['slot'] // 360 * STEP
                    if first is None:
                        first = current = start
                        if cutoff - first > 2 * 366 * 86400:
                            raise ValueError('Review datasets spanning over two years.')
                    if start != current:
                        base['session'] = '|'.join(sorted({r['session'] for r in rows}))
                        self._write_bin(writer, base, current, rows, statistics)
                        for gap in range(current + STEP, start, STEP):
                            self._write_bin(writer, base, gap, [], statistics)
                        current, rows = start, []
                    rows.append(row)
                    last_id = max(last_id, row['id'])
                if not rows:
                    raise ValueError('No complete intervals are available in the selected sessions.')
                base['session'] = '|'.join(sorted({r['session'] for r in rows}))
                self._write_bin(writer, base, current, rows, statistics)
                for gap in range(current + STEP, cutoff, STEP):
                    self._write_bin(writer, base, gap, [], statistics)
        provenance = {'data_kind': 'real_occupancy', 'target': 'mean_people_present',
                      'availability_clock': 'immutable_ingestion', 'coverage_method': 'distinct_5_second_slots',
                      'aggregation_version': 'tablepulse-halfhour-v1', 'source_quality_verified': True,
                      **{k: review[k] for k in keys}, 'stream_ids': selected,
                      'availability_provenance_evidence': 'Append-only raw ingestion timestamps; aggregate availability=max(interval end, contributing ingestion times).',
                      'room_id': base['room'], 'source': base['source'], 'configuration_version': base['configuration_version'],
                      'operating_schedule': self.schedule, 'exported_at_utc': stamp(now),
                      'last_observation_id': last_id, 'source_review_supplied_by_operator': True,
                      'model_fitted': False, 'accuracy_accepted_by_this_tool': False}
        atomic_json(output / 'provenance.json', provenance)
        atomic_json(output / 'manifest.json', {'csv_sha256': hashlib.sha256((output / 'occupancy_bins.csv').read_bytes()).hexdigest(),
                                             'provenance_sha256': checksum(provenance), **statistics})
        return output
