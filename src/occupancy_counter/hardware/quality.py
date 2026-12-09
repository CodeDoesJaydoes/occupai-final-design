"""Durable measurement-gap warnings; never creates or estimates crossing events."""
from datetime import datetime
import json
import uuid

STATES = {"normal", "degraded", "poor", "recovering"}
REASONS = {"boot_unobserved", "coverage_loss", "frame_gap", "unresolved_passage", "sensor_fault", "calibration"}


def create_schema(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS sensor_quality (
          node_id TEXT NOT NULL REFERENCES devices(node_id), epoch TEXT NOT NULL,
          revision INTEGER NOT NULL, acknowledged INTEGER NOT NULL DEFAULT 0,
          reason TEXT NOT NULL, observed_at TEXT NOT NULL,
          PRIMARY KEY(node_id,epoch)
        );
        CREATE TABLE IF NOT EXISTS sensor_quality_gaps (
          node_id TEXT NOT NULL, epoch TEXT NOT NULL, revision INTEGER NOT NULL,
          reason TEXT NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER,
          first_received_at TEXT NOT NULL, unreported_revisions INTEGER NOT NULL,
          PRIMARY KEY(node_id,epoch,revision)
        );
    """)


def normalize(value):
    from .store import APIError
    if value is None:
        return None
    if not isinstance(value, dict) or value.get("policy") not in ("coverage-v1", "coverage16-v1", "coverage16-v2", "coverage12-v3"):
        raise APIError("Unsupported sensor quality report.")
    row_count = 3 if value["policy"] == "coverage-v1" else 4
    try:
        epoch = str(uuid.UUID(value["epoch"]))
    except (KeyError, ValueError, TypeError, AttributeError) as exc:
        raise APIError("Sensor quality epoch must be a UUID.") from exc
    if value.get("state") not in STATES or value.get("gap_reason") not in REASONS:
        raise APIError("Unsupported sensor quality state or gap reason.")
    result = {k: value[k] for k in ("policy", "state", "gap_reason")}
    result["epoch"] = epoch
    for key in ("revision", "gap_start_ms", "gap_end_ms"):
        item = value.get(key)
        if key == "gap_end_ms" and item is None:
            result[key] = None
            continue
        if type(item) is not int or not 0 <= item <= (2**32-1 if key == "revision" else 2**53-1):
            raise APIError(f"Invalid sensor quality {key}.")
        result[key] = item
    if not result["revision"] or (result["gap_end_ms"] is not None and result["gap_end_ms"] < result["gap_start_ms"]):
        raise APIError("Invalid sensor quality gap interval.")
    rows = value.get("valid_per_row")
    if not isinstance(rows, list) or len(rows) != row_count or any(type(n) is not int or not 0 <= n <= 4 for n in rows):
        raise APIError(f"Sensor quality needs {row_count} valid-cell row counts.")
    result["valid_per_row"] = rows
    primary_rows = rows[:3] if value["policy"] == "coverage12-v3" else rows
    if result["state"] == "normal" and (primary_rows != [4] * len(primary_rows) or result["gap_end_ms"] is None):
        raise APIError("Normal quality requires complete coverage and a closed gap.")
    for key in ("ambient_max_kcps_spad", "signal_min_kcps_spad", "sigma_max_mm", "valid_targets", "invalid_targets"):
        if key in value:
            item = value[key]
            if item is not None and (type(item) is not int or not 0 <= item <= 2**32-1):
                raise APIError(f"Invalid sensor quality {key}.")
            result[key] = item
    if ("valid_targets" in result and result["valid_targets"] != sum(rows)) or (
            "invalid_targets" in result and result["invalid_targets"] != 4*row_count-sum(rows)):
        raise APIError("Sensor quality target counts must match row coverage.")
    return result


def observe(db, node, report, now):
    if report is None:
        return None
    old = db.execute("SELECT * FROM sensor_quality WHERE node_id=? AND epoch=?", (node, report["epoch"])).fetchone()
    previous = old["revision"] if old else 0
    if report["revision"] < previous:
        from .store import APIError
        raise APIError("Sensor quality revision cannot move backwards.", 409)
    existing = db.execute("SELECT * FROM sensor_quality_gaps WHERE node_id=? AND epoch=? AND revision=?", (node, report["epoch"], report["revision"])).fetchone()
    if existing and (existing["reason"] != report["gap_reason"] or existing["start_ms"] != report["gap_start_ms"]
                     or (existing["end_ms"] is not None and existing["end_ms"] != report["gap_end_ms"])):
        from .store import APIError
        raise APIError("A sensor gap identity cannot be rewritten.", 409)
    db.execute("INSERT INTO sensor_quality VALUES (?,?,?,0,?,?) ON CONFLICT(node_id,epoch) DO UPDATE SET revision=excluded.revision,reason=excluded.reason,observed_at=excluded.observed_at",
               (node, report["epoch"], report["revision"], report["gap_reason"], now))
    db.execute("INSERT INTO sensor_quality_gaps VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(node_id,epoch,revision) DO UPDATE SET end_ms=COALESCE(sensor_quality_gaps.end_ms,excluded.end_ms)",
               (node, report["epoch"], report["revision"], report["gap_reason"], report["gap_start_ms"], report["gap_end_ms"], now, max(0, report["revision"]-previous-1)))
    row = db.execute("SELECT acknowledged FROM sensor_quality WHERE node_id=? AND epoch=?", (node, report["epoch"])).fetchone()
    return {"epoch": report["epoch"], "revision": row["acknowledged"]}


def available(db):
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sensor_quality'").fetchone() is not None


def overview(db, node, diagnostics):
    from .store import APIError
    try:
        current = normalize(diagnostics.get("quality"))
    except APIError:
        current = None
    pending, gaps = [], []
    if available(db):
        pending = [dict(r) for r in db.execute("SELECT epoch,revision,acknowledged,reason,observed_at FROM sensor_quality WHERE node_id=? AND revision>acknowledged", (node,))]
        gaps = [dict(r) for r in db.execute("SELECT reason,start_ms,end_ms,first_received_at,unreported_revisions FROM sensor_quality_gaps WHERE node_id=? ORDER BY rowid DESC LIMIT 5", (node,))]
    return {"monitor": current, "uncertain": bool(pending), "pending_gaps": pending, "recent_gaps": gaps}


def counting_quality_usable(report):
    """V2 can be usable with fluctuating corners while still reporting degraded.

    This never closes a gap or acknowledges it. A real operator count, a fresh
    heartbeat and an ARMED counter are still required by reconcile_room.
    """
    if not report or report.get("gap_end_ms") is None:
        return False
    if report.get("state") == "normal":
        return True
    rows = report.get("valid_per_row", [])
    if report.get("policy") == "coverage12-v3":
        return (report.get("state") == "degraded" and len(rows) == 4
                and sum(rows[:3]) >= 9 and min(rows[:3]) >= 2)
    return (report.get("policy") == "coverage16-v2"
            and report.get("state") == "degraded" and len(rows) == 4
            and sum(rows) >= 12 and min(rows) >= 2)


def reconcile_room(db, room, now):
    """Acknowledge recorded revisions after the operator acts and coverage recovers."""
    if not available(db):
        return
    from .store import APIError
    nodes = db.execute("SELECT n.node_id,h.observed_at,h.state,h.diagnostics FROM devices n JOIN doors d USING(door_id) LEFT JOIN device_health h USING(node_id) WHERE d.room_id=? AND n.active=1", (room,)).fetchall()
    for node in nodes:
        pending = db.execute("SELECT 1 FROM sensor_quality WHERE node_id=? AND revision>acknowledged", (node["node_id"],)).fetchone()
        if not pending:
            continue
        diagnostics = json.loads(node["diagnostics"] or "{}")
        report = normalize(diagnostics.get("quality"))
        age = (datetime.fromisoformat(now.replace("Z", "+00:00"))-datetime.fromisoformat(node["observed_at"].replace("Z", "+00:00"))).total_seconds() if node["observed_at"] else 1e9
        if (not counting_quality_usable(report) or not 0 <= age <= 30 or node["state"] != "ready"
                or diagnostics.get("counter_state") != "ARMED"):
            raise APIError("Wait for fresh usable sensor coverage and a clear doorway before verifying the count.", 409)
    for node in nodes:
        db.execute("UPDATE sensor_quality SET acknowledged=revision WHERE node_id=?", (node["node_id"],))
