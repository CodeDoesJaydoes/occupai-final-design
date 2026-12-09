"""Read-only, local sensor overview. Never loads credentials or writes the ledger."""
from pathlib import Path
import json
import sqlite3
import time
from urllib.request import ProxyHandler, build_opener, Request
from urllib.error import URLError, HTTPError

from occupancy_counter.hardware.store import ReadOnlyStore, utc_now


def set_starting_count(project_root, data):
    """Use the signed-in local operator's request with the existing receiver."""
    from occupancy_counter.hardware.store import APIError
    try:
        credentials = json.loads((project_root / 'data/hardware/credentials.json').read_text())
        payload = {'room_id': data.get('room_id'), 'count': data.get('count'),
                   'reason': 'Starting count verified in OccupAI workspace'}
        request = Request('http://127.0.0.1:8766/api/v1/reconciliations',
                          data=json.dumps(payload).encode(), headers={
                              'Content-Type': 'application/json',
                              'Authorization': 'Bearer ' + credentials['admin_token']})
        with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
            return json.load(response)
    except HTTPError as exc:
        raise APIError(json.load(exc).get('error', 'Starting count could not be saved.'), exc.code) from exc
    except (OSError, URLError, ValueError, KeyError) as exc:
        raise APIError('The local sensor receiver is unavailable.', 503) from exc


def reset_room(project_root, data, automatic_review, planning_workspace, reviewer):
    """Reset through the authenticated receiver, then archive current flag lists.

    On a partial failure the client retries the SAME request ID. The receiver
    won't reset twice; flags are bounded to the original reset time.
    """
    from datetime import datetime
    from occupancy_counter.hardware.store import APIError
    if set(data) != {'room_id', 'request_id'}:
        raise APIError('Use room_id and request_id for a room reset.')
    try:
        credentials = json.loads((project_root / 'data/hardware/credentials.json').read_text())
        request = Request('http://127.0.0.1:8766/api/v1/room-reset',
                          data=json.dumps(data).encode(), headers={
                              'Content-Type': 'application/json',
                              'Authorization': 'Bearer ' + credentials['admin_token']})
        with build_opener(ProxyHandler({})).open(request, timeout=5) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise APIError(json.load(exc).get('error', 'Room could not be reset.'), exc.code) from exc
    except (OSError, URLError, ValueError, KeyError) as exc:
        raise APIError('Reset outcome could not be confirmed. Retry this reset.', 503) from exc
    cutoff = datetime.fromisoformat(result['reset_at'].replace('Z', '+00:00')).timestamp()
    payload = {'room': data['room_id'], 'reviewed_by': reviewer}
    try:
        archived = automatic_review.clear_issues(payload, now=cutoff)
        planning_cleared = 0
        if planning_workspace.defaults.get('room') == data['room_id']:
            planning_cleared = planning_workspace.automatic.clear_issues(
                payload, now=planning_workspace.snapshot)['cleared']
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise APIError('Counts were reset, but flagged lists could not be cleared. Retry this reset to finish.', 503) from exc
    return result | {'cleared_flags': archived['cleared'], 'planning_cleared_flags': planning_cleared,
                     'message': 'Room reset. Occupancy, entries and exits restarted at zero; flagged-review lists cleared.'}


def forward_sensor_mode(data, authorization):
    """Forward operator-authorized control only to the fixed local receiver."""
    from occupancy_counter.hardware.store import APIError
    request = Request('http://127.0.0.1:8766/api/v1/sensor-mode',
                      data=json.dumps(data).encode(),
                      headers={'Content-Type': 'application/json', 'Authorization': authorization})
    try:
        with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
            return json.load(response)
    except HTTPError as exc:
        raise APIError(json.load(exc).get('error', 'Mode request failed.'), exc.code) from exc
    except (OSError, URLError, ValueError) as exc:
        raise APIError('The local sensor receiver is unavailable.', 503) from exc


def sensor_snapshot(project_root: Path) -> dict:
    receiver_online = False
    try:
        # Fixed loopback URL; no browser-controlled address or credential forwarding.
        with build_opener(ProxyHandler({})).open("http://127.0.0.1:8766/api/v1/health", timeout=0.5) as response:
            health = json.loads(response.read(4096))
            receiver_online = health.get("ok") is True and health.get("service") == "TablePulse doorway backend"
    except (OSError, URLError, ValueError):
        pass
    try:
        state = ReadOnlyStore(project_root / "data/hardware/tablepulse.sqlite3").state(daily=True)
    except (sqlite3.Error, OSError, ValueError, KeyError):
        return {"available": False, "receiver_online": receiver_online,
                "message": "Sensor records are unavailable. Start the local sensor service.",
                "server_time_utc": utc_now(), "rooms": [], "devices": [], "events": []}
    from occupancy_counter.ui.counting_confirmation import confirmation_for
    from occupancy_counter.hardware.quality import counting_quality_usable
    # Operator confirmation supersedes the current unvalidated assertion only.
    # Raw firmware diagnostics, measurement warnings and saved history stay intact.
    for node in state['devices']:
        node['counting_confirmation'] = confirmation_for(project_root, node)
        node['counting_coverage_usable'] = counting_quality_usable(node['sensor_quality']['monitor'])
    from occupancy_counter.forecasting.notice_resolution import set_notice_state
    set_notice_state(project_root,state['devices'])
    for room in state['rooms']:
        confirmed_nodes = {n['node_id'] for n in state['devices']
                           if n['room_id'] == room['room_id'] and n['counting_confirmation']}
        room['quality_flags'] = [f for f in room['quality_flags']
                                 if f not in {f'COUNTING_UNVALIDATED:{n}' for n in confirmed_nodes}]
        room['status'] = 'uncertain' if room['quality_flags'] else 'ready'
    # Expose only display fields, never credentials, arbitrary device diagnostics or notes.
    rooms = [{key: room[key] for key in ("room_id", "name", "capacity", "count", "raw_balance",
              "quality_flags", "status", "entries", "exits", "counting_day", "count_reset_at_utc",
              "count_reset_timezone", "count_basis", "count_policy", "boundary_adjustments", "count_adjustment")} for room in state["rooms"]]
    for room, original in zip(rooms, state['rooms']):
        reconciliation = original.get('last_reconciliation')
        baseline = (f"reconciliation:{reconciliation['id']}:{reconciliation['created_at']}"
                    if reconciliation else "midnight")
        room['ledger_session'] = f"day:{room['counting_day']}:{baseline}:projection:{room['count_policy']}"
    devices = [{key: node[key] for key in ("node_id", "door_id", "door_name", "room_id", "online", "state",
                "age_seconds", "observed_at", "firmware_version", "sequence_gap", "mode_control", "sensor_quality",
                "counting_confirmation", "counting_coverage_usable")} |
               {"diagnostics": {key: node["diagnostics"][key] for key in
                 ("valid_zones", "calibrated", "time_synced", "queued_events", "lost_events", "counting_validated",
                  "resolution", "frequency_hz", "ranging_mode", "resolution_control", "sensor_ready", "sensor_config_version", "config_version",
                  "counter_state", "counter_reason", "lost_events")
                 if key in node["diagnostics"]}} for node in state["devices"]]
    door_rooms = {door["door_id"]: door["room_id"] for door in state["doors"]}
    events = [{key: event.get(key) for key in ("event_id", "node_id", "door_id", "direction",
               "sequence", "confidence", "firmware_version", "quality_flags", "server_received_at_utc", "device_time_utc")} |
              {"room_id": door_rooms.get(event["door_id"])} for event in state["events"]]
    return {"available": True, "receiver_online": receiver_online, "rooms": rooms, "devices": devices,
            "events": events, "server_time_utc": state["server_time_utc"], "total_events": state["total_events"],
            "heartbeat_stale_seconds": state["heartbeat_stale_seconds"]}


def confirm_reviewed_crossing(project_root, data, automatic_review, reviewer):
    """Confirm one missing crossing on a real flag, through the local receiver."""
    from occupancy_counter.hardware.store import APIError
    if not isinstance(data,dict) or set(data)-{'room','issue_id','direction','note','expected_count'}:
        raise APIError('Use the missed-crossing review fields.')
    room=data.get('room','room-1')
    issue=next((i for i in automatic_review.issues(room,30,include_cleared=True)['issues']
                if i['issue_id']==data.get('issue_id')),None)
    if not issue or (not issue.get('can_confirm_crossing') and not issue.get('count_correction')):
        raise APIError('Choose a missing-crossing flag from the live sensor review queue. Recorded crossings already affect the count.',409)
    payload=dict(room_id=room,issue_id=issue['issue_id'],direction=data.get('direction'),
                 reviewed_by=reviewer,note=data.get('note',''),evidence_time=issue['time'],
                 expected_count=data.get('expected_count'))
    result = _send_crossing(project_root, 'reviewed-crossings', payload,
                            'Correction outcome could not be confirmed. Retry the same flag and direction.')
    c=result['correction']
    # The receiver's unique correction is authoritative even if this secondary
    # queue write fails. A retry never changes the count a second time.
    automatic_review._mark_reviewed([issue['issue_id']],c['reviewed_by'],c['note'],time.time())
    result['message']=f"Confirmed {'entry' if c['direction']=='ENTER' else 'exit'}: {c['previous_count']} → {c['new_count']}. Original sensor evidence retained."
    return result


def add_manual_crossing(project_root, data, reviewer):
    from occupancy_counter.hardware.store import APIError
    if set(data) != {'room_id', 'request_id', 'direction', 'counting_day'}:
        raise APIError('Use the manual crossing fields.')
    result = _send_crossing(project_root, 'manual-crossings', dict(data, reviewed_by=reviewer),
                            'Could not confirm the crossing. Use the same button to retry.')
    action = 'Entry' if result['correction']['direction'] == 'ENTER' else 'Exit'
    result['message'] = f"{action} already recorded." if result['duplicate'] else f"{action} added."
    return result


def _send_crossing(project_root, endpoint, payload, retry_message):
    from occupancy_counter.hardware.store import APIError
    try:
        credentials=json.loads((project_root/'data/hardware/credentials.json').read_text())
        request=Request(f'http://127.0.0.1:8766/api/v1/{endpoint}',data=json.dumps(payload).encode(),
                        headers={'Content-Type':'application/json','Authorization':'Bearer '+credentials['admin_token']})
        with build_opener(ProxyHandler({})).open(request,timeout=5) as response:
            return json.load(response)
    except HTTPError as exc:
        raise APIError(json.load(exc).get('error','Crossing could not be confirmed.'),exc.code) from exc
    except (OSError,URLError,ValueError,KeyError) as exc:
        raise APIError(retry_message,503) from exc
