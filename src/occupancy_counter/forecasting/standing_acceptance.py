"""Apply scoped operator decisions to observations available at forecast time."""
from datetime import datetime
from pathlib import Path
import json
import sqlite3
import uuid


def standing_reviews(root, as_of, room=None, source=None):
    if source not in (None, 'sensor'):
        return []
    root = Path(root)
    try:
        saved = json.loads((root/'data/hardware/operator_counting_confirmations.json').read_text())
        if saved.get('schema') != 'operator-counting-confirmation-v1':
            return []
        latest_policies = {}
        for row in saved['confirmations']:
            uuid.UUID(row['confirmation_id'])
            at = datetime.fromisoformat(row['confirmed_at'].replace('Z', '+00:00'))
            if at.utcoffset() is None or at.timestamp() > as_of:
                continue
            if not row.get('confirmed_by') or not row.get('evidence'):
                continue
            if not all(isinstance(row.get(k), str) and row[k] for k in
                       ('room_id','node_id','door_id','firmware_version','config_version')):
                continue
            if room is None or row['room_id'] == room:
                key = tuple(row[k] for k in ('room_id','node_id','door_id','firmware_version','config_version'))
                if key not in latest_policies or at.timestamp() >= latest_policies[key][1]:
                    latest_policies[key] = (row, at.timestamp())
        policies = [(p,t) for p,t in latest_policies.values() if p.get('confirmed') is True
                    and p.get('accept_future_observations') is True]
        if not policies:
            return []
        db = sqlite3.connect((root/'data/analytics/forecast.sqlite3').resolve().as_uri()+'?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        try:
            streams = db.execute("SELECT s.*,MAX(o.observed_at) AS last_observed FROM streams s "
                                 "JOIN observations o USING(stream_id) WHERE s.source='sensor' "
                                 'AND o.observed_at<=? AND o.ingested_at<=? GROUP BY s.stream_id',
                                 (as_of, as_of)).fetchall()
        finally:
            db.close()
        result = []
        for stream in streams:
            nodes = json.loads(stream['configuration_json']).get('nodes', [])
            # This policy covers exactly one recorded node and room. A new
            # firmware/calibration/node or additional node needs its own decision.
            if not isinstance(nodes, list) or len(nodes) != 1:
                continue
            node = nodes[0]
            matching = [(p,t) for p,t in policies if stream['room'] == p['room_id'] and
                        all(node.get(k) == p[k] for k in ('node_id','door_id','firmware_version')) and
                        node.get('sensor_config_version') == p['config_version']]
            if not matching:
                continue
            policy, at = max(matching, key=lambda item:item[1])
            # An explicit range can cover saved observations while the decision
            # itself only becomes available at the actual confirmation time.
            valid_from = at
            if 'observations_from' in policy:
                try:
                    start = datetime.fromisoformat(policy['observations_from'].replace('Z', '+00:00'))
                    if start.utcoffset() is None or start.timestamp() > at:
                        continue
                    valid_from = start.timestamp()
                except (ValueError, TypeError, AttributeError, OverflowError):
                    continue
            if stream['last_observed'] < valid_from:
                continue
            flags = ['PHYSICAL_COUNTING_UNVALIDATED', 'LEDGER_UNCERTAIN',
                     'COUNTING_UNVALIDATED:'+policy['node_id'],
                     'POSSIBLE_MISSED_CROSSINGS:'+policy['node_id']]
            if policy.get('accept_degraded_coverage') is True:
                flags.append('SENSOR_QUALITY:'+policy['node_id']+':degraded')
            result.append(dict(record_id='standing-'+policy['confirmation_id']+'-'+stream['stream_id'],
                revision=1, room=stream['room'], source='sensor', regime='operator-confirmed',
                target='people_present', known_at=at, recorded_at=at, valid_from=valid_from,
                valid_to=stream['last_observed']+.000001, active=1,
                data=dict(accepted=True, operator_attested=True, review_method='standing_operator_policy',
                          reviewed_by=policy['confirmed_by'], evidence=policy['evidence'], domains=['counts'],
                          stream_ids=[stream['stream_id']],
                          accepted_quality_flags=flags,
                          policy_id=policy['confirmation_id'])))
        return result
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return []
