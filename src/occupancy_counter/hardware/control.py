"""Local operator requests, delivered and acknowledged through node heartbeats."""
import json
import uuid
from datetime import datetime, timedelta, timezone

from .store import APIError, integer, text_field, utc_now


def control_state(db, node):
    # A read-only workspace may open an older ledger before the receiver migrates it.
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sensor_controls'").fetchone():
        return None
    row = db.execute("SELECT * FROM sensor_controls WHERE node_id=?", (node,)).fetchone()
    if row is None:
        return None
    result = dict(row)
    if result['status'] == 'pending' and result['expires_at'] <= utc_now():
        result['status'] = 'expired'
    return result


def request_resolution(store, data):
    node = text_field(data, 'node_id')
    resolution = integer(data, 'resolution', 16, 64)
    if resolution not in (16, 64):
        raise APIError('Choose 4×4 or 8×8.')
    now = datetime.now(timezone.utc)
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        dev = db.execute('SELECT active FROM devices WHERE node_id=?', (node,)).fetchone()
        if not dev or not dev['active']:
            raise APIError('Unknown or inactive sensor.', 404)
        health = db.execute('SELECT * FROM device_health WHERE node_id=?', (node,)).fetchone()
        if not health or (now-datetime.fromisoformat(health['observed_at'].replace('Z','+00:00'))).total_seconds() > 30:
            raise APIError('The sensor is offline. Reconnect it before switching modes.', 409)
        diag = json.loads(health['diagnostics'])
        if diag.get('resolution_control') != 1:
            raise APIError('This sensor needs the mode-switch firmware update.', 409)
        if not diag.get('sensor_ready') or not diag.get('time_synced') or health['state'] in ('calibrating', 'queue_full', 'storage_error') or diag.get('queued_events', 0):
            raise APIError('Wait for the sensor to be ready, time synced and its event buffer empty.', 409)
        previous = control_state(db, node)
        if previous and previous['status'] == 'pending':
            if previous['resolution'] != resolution:
                raise APIError('A mode change is already pending. Wait for confirmation.', 409)
            return {'ok': True, 'control': previous}
        if diag.get('resolution') == resolution:
            return {'ok': True, 'control': previous, 'already_applied': True}
        requested = utc_now()
        expires = (now+timedelta(seconds=120)).isoformat(timespec='milliseconds').replace('+00:00','Z')
        db.execute('INSERT INTO sensor_controls VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(node_id) DO UPDATE SET request_id=excluded.request_id,resolution=excluded.resolution,status=excluded.status,requested_at=excluded.requested_at,expires_at=excluded.expires_at,completed_at=NULL,error=NULL',
                   (node, str(uuid.uuid4()), resolution, 'pending', requested, expires, None, None))
        return {'ok': True, 'control': control_state(db, node)}


def heartbeat_control(db, node, diagnostics):
    control = control_state(db, node)
    if not control:
        return None
    ack = diagnostics.get('mode_ack')
    if control['status'] in ('pending', 'expired') and isinstance(ack, dict) and ack.get('request_id') == control['request_id']:
        confirmed = (ack.get('success') is True and diagnostics.get('resolution') == control['resolution']
                     and diagnostics.get('sensor_ready') is True and diagnostics.get('frequency_hz') == 15
                     and diagnostics.get('ranging_mode') == 1 and diagnostics.get('calibrated') is False
                     and diagnostics.get('config_version') == '')
        error = None if confirmed else str(ack.get('error') or 'Sensor did not confirm the requested mode.')[:160]
        db.execute('UPDATE sensor_controls SET status=?,completed_at=?,error=? WHERE node_id=?',
                   ('applied' if confirmed else 'failed', utc_now(), error, node))
        return None
    if control['status'] == 'expired':
        db.execute("UPDATE sensor_controls SET status='expired' WHERE node_id=?", (node,))
        return None
    if control['status'] != 'pending':
        return None
    return {'request_id': control['request_id'], 'resolution': control['resolution'],
            'expires_epoch': int(datetime.fromisoformat(control['expires_at'].replace('Z','+00:00')).timestamp())}
