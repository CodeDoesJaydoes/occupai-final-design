"""Portable SARIMAX fitted to estimated history plus assumed-valid sensor data."""
import hashlib
import json
import math
from pathlib import Path
import time

from .simulation import features, predict, sensor_anchor, stamp, STEP

MODEL_FOLDER = 'models/history_sarimax_20261114'
DATA_KIND = 'estimated_history_with_assumed_valid_sensor'


def load_model(root):
    folder = Path(root)/MODEL_FOLDER
    raw = (folder/'model.json').read_bytes()
    receipt = json.loads((folder/'FIT_RECEIPT.json').read_text())
    if hashlib.sha256(raw).hexdigest() != receipt['model_sha256']:
        raise ValueError('History-adapted SARIMAX checksum failed.')
    model = json.loads(raw)
    if (model.get('schema_version') != 1 or model.get('training_data_kind') != DATA_KIND
            or model.get('contains_estimated_history') is not True
            or model.get('real_world_accuracy_validated') is not False
            or model.get('order') != [1, 0, 0]
            or model.get('feature_names') != features(0)[0]
            or len(model.get('coefficients', [])) != 11
            or not all(type(v) in (int, float) and math.isfinite(v) for v in model['coefficients'])
            or not math.isfinite(model['ar1']) or abs(model['ar1']) >= 1
            or not math.isfinite(model['innovation_variance']) or model['innovation_variance'] <= 0
            or not math.isfinite(model['last_observed_residual'])
            or not math.isfinite(model['last_observed_start'])
            or not math.isfinite(model['training_end_unix'])
            or not model['training_summary'].get('real_observations')):
        raise ValueError('Unsupported history-adapted SARIMAX model.')
    return model


def report(root, room='room-1', anchor=False, days=7, now=None):
    if type(anchor) is not bool:
        raise ValueError('Choose whether to use a sensor anchor.')
    model = load_model(root)
    if room != model['room_id']:
        raise ValueError('This history-adapted model was prepared for room-1 only.')
    now = time.time() if now is None else now
    observation = sensor_anchor(root, room, now) if anchor else None
    training = model['training_summary']
    message = (f"SARIMAX fitted to {training['real_observations']:,} recorded doorway readings "
               f"in {training['recorded_half_hours']} half-hours, plus {training['estimated_half_hours']} "
               'estimated half-hours. Recorded history is treated as valid under the operator’s '
               'project assumption, including flagged readings. Real occupancy forecast accuracy is unmeasured.')
    if observation:
        message += ' A fresh accepted sensor count adjusts the near-term level.'
    elif anchor:
        message += ' No fresh accepted sensor count is available; the fitted history forecast is shown.'
    return {'status': 'experimental', 'synthetic': False, 'contains_estimated_history': True,
            'training_data_kind': DATA_KIND, 'real_world_accuracy_validated': False,
            'model_id': model['model_id'], 'room_id': room, 'timezone': 'Africa/Johannesburg',
            'issued_at': stamp(now), 'horizon_days': days, 'interval_seconds': STEP,
            'message': message, 'training': training, 'history_assumption': model['history_assumption'],
            'anchor_requested': anchor, 'anchor_applied': observation is not None,
            'sensor_anchor': observation, 'points': predict(model, now, days, observation),
            'uncertainty': 'Conditional model ranges only; estimated-history assumptions, partial-bin sampling, '
                           'measurement errors and fitted-parameter uncertainty are not included.',
            'fit_method': model['regularisation'],
            'anchoring_method': 'Optional fresh accepted count adjusts the current level with AR(1) decay. '
                                'The model parameters stay fixed until another explicit history fit.'}
