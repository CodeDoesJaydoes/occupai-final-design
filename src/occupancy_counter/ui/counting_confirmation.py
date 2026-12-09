"""Scoped operator counting confirmation, separate from device telemetry and trials."""
from datetime import datetime, timezone
import json
import uuid


def confirmation_for(root, node):
    """Return only an explicit confirmation for this exact installed configuration."""
    try:
        saved = json.loads((root / 'data/hardware/operator_counting_confirmations.json').read_text())
        if saved.get('schema') != 'operator-counting-confirmation-v1':
            return None
        diag = node.get('diagnostics', {})
        scope = dict(node_id=node.get('node_id'), door_id=node.get('door_id'),
                     firmware_version=node.get('firmware_version'),
                     config_version=diag.get('sensor_config_version') or diag.get('config_version'))
        if not all(isinstance(v, str) and v for v in scope.values()):
            return None
        for row in reversed(saved['confirmations']):
            if row.get('confirmed') is not True or any(row.get(k) != v for k, v in scope.items()):
                continue
            uuid.UUID(row['confirmation_id'])
            at = datetime.fromisoformat(row['confirmed_at'].replace('Z', '+00:00'))
            if at.tzinfo is None or at > datetime.now(timezone.utc):
                continue
            if not row.get('confirmed_by') or not row.get('evidence'):
                continue
            return {k: row[k] for k in ('confirmation_id', 'confirmed', 'confirmed_at', 'confirmed_by')}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        pass
    return None
