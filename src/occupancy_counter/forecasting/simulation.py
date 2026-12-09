"""Fixed-parameter synthetic SARIMAX inference; no fitting or history writes."""
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
from statistics import NormalDist
import time
from zoneinfo import ZoneInfo

from .reviews import adjudicate, load_reviews

ZA = ZoneInfo('Africa/Johannesburg')
STEP = 1800
MODEL_FOLDER = 'models/simulation_sarimax_20261109'


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace('+00:00', 'Z')


def features(seconds):
    local = datetime.fromtimestamp(seconds, ZA)
    slot = local.weekday()*48 + local.hour*2 + local.minute//30
    names, values = ['constant'], [1.0]
    for label, period, order in [('daily', 48, 3), ('weekly', 336, 2)]:
        for k in range(1, order+1):
            angle = 2*math.pi*k*slot/period
            names.extend([f'{label}_sin_{k}', f'{label}_cos_{k}'])
            values.extend([math.sin(angle), math.cos(angle)])
    return names, values


def baseline(model, seconds):
    names, values = features(seconds)
    if names != model['feature_names']:
        raise ValueError('Simulation feature specification differs from the saved model.')
    return math.fsum(a*b for a, b in zip(values, model['coefficients']))


def distribution(mu, variance):
    sigma = math.sqrt(max(0, variance))
    normal = NormalDist()
    mean = (math.exp(mu+variance/2)*normal.cdf((mu+variance)/sigma)
            - normal.cdf(mu/sigma)) if sigma else max(0, math.expm1(mu))
    result = {'count': max(0, mean), 'median': max(0, math.expm1(mu))}
    for level, probability in [('80', 0.8), ('95', 0.95)]:
        delta = normal.inv_cdf((1+probability)/2)*sigma
        result.update({f'lower{level}': max(0, math.expm1(mu-delta)),
                       f'upper{level}': max(0, math.expm1(mu+delta))})
    if not all(math.isfinite(v) for v in result.values()):
        raise ValueError('Simulation forecast exceeded the numerical range.')
    return result


def load_model(root):
    folder = Path(root)/MODEL_FOLDER
    raw = (folder/'model.json').read_bytes()
    receipt = json.loads((folder/'FIT_RECEIPT.json').read_text())
    if hashlib.sha256(raw).hexdigest() != receipt['model_sha256']:
        raise ValueError('Simulation model checksum failed.')
    model = json.loads(raw)
    if (model.get('schema_version') != 1 or model.get('training_data_kind') != 'synthetic_estimated_occupancy'
            or model.get('synthetic') is not True or model.get('real_world_accuracy_validated') is not False
            or model.get('order') != [1, 0, 0] or len(model.get('coefficients', [])) != 11
            or not all(type(v) in (int, float) and math.isfinite(v) for v in model['coefficients'])
            or not math.isfinite(model['ar1']) or abs(model['ar1']) >= 1
            or not math.isfinite(model['innovation_variance']) or model['innovation_variance'] <= 0
            or not math.isfinite(model['last_observed_residual'])
            or not math.isfinite(model['last_observed_start'])):
        raise ValueError('Unsupported or invalid simulation model.')
    return model


def sensor_anchor(root, room, now):
    """Read only a fresh accepted count; do not reinterpret stale/flagged readings."""
    path = Path(root)/'data/analytics/forecast.sqlite3'
    if not path.exists():
        return None
    reviews = load_reviews(root, now, room, 'sensor')
    db = sqlite3.connect(path.resolve().as_uri()+'?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute('SELECT o.* FROM observations o JOIN streams s USING(stream_id) '
                          "WHERE s.room=? AND s.source='sensor' AND o.observed_at>=? "
                          'AND o.observed_at<=? AND o.ingested_at<=? ORDER BY o.observed_at DESC,o.id DESC',
                          (room, now-30, now, now)).fetchall()
    finally:
        db.close()
    # A flagged latest reading must not be replaced by an older accepted state.
    if not rows:
        return None
    latest = adjudicate(rows[0], reviews)
    same_slot = [r for r in rows if r['slot'] == latest['slot']]
    if len({r['stream_id'] for r in same_slot}) != 1 or not latest['effective_quality_ok']:
        return None
    return {'count': latest['count'], 'observed_at': stamp(latest['observed_at']),
            'observed_unix': latest['observed_at'], 'age_seconds': round(now-latest['observed_at'], 2),
            'stream_id': latest['stream_id'], 'observation_id': latest['id'],
            'operator_review_id': latest['operator_review_id'],
            'automatic_review_id': latest['automatic_review_id']}


def predict(model, now, days=7, anchor=None):
    if type(days) is not int or days not in (1, 3, 7):
        raise ValueError('Choose 1, 3 or 7 forecast days.')
    if not math.isfinite(now) or now < model['training_end_unix']:
        raise ValueError('Forecast issue cannot precede the simulation training cutoff.')
    first = (int(now//STEP)+1)*STEP
    origin = model['last_observed_start']
    residual = model['last_observed_residual']
    if anchor is not None:
        origin = int(anchor['observed_unix']//STEP)*STEP
        residual = math.log1p(anchor['count'])-baseline(model, origin)
    phi, variance = model['ar1'], model['innovation_variance']
    points = []
    for i in range(days*48):
        start = first+i*STEP
        local = datetime.fromtimestamp(start, ZA)
        planned = 8 <= local.hour < 19
        steps = int((start-origin)//STEP)
        if steps < 1:
            raise ValueError('Forecast cannot reuse a target observation.')
        error = phi**steps*residual
        prediction_variance = variance*(1-phi**(2*steps))/(1-phi*phi)
        values = distribution(baseline(model, start)+error, prediction_variance) if planned else {
            k: None for k in ('count', 'median', 'lower80', 'upper80', 'lower95', 'upper95')}
        points.append({'time': stamp(start+STEP), 'interval_start': stamp(start),
                       'local_start': local.isoformat(), **values,
                       'status': 'forecast' if planned else 'outside_operating_hours'})
    return points


def report(root, room='room-1', anchor=False, days=7, now=None):
    if type(anchor) is not bool:
        raise ValueError('Choose whether to use a sensor anchor.')
    model = load_model(root)
    if room != model['room_id']:
        raise ValueError('This simulation was prepared for room-1 only.')
    now = time.time() if now is None else now
    observation = sensor_anchor(root, room, now) if anchor else None
    points = predict(model, now, days, observation)
    message = 'Fitted to eight weeks of estimated data. Forecast accuracy on real occupancy is unmeasured.'
    if observation:
        message += (' A fresh accepted sensor count adjusts the near-term forecast; '
                    'daily and weekly patterns still come from simulation.')
    elif anchor:
        message += ' No fresh accepted sensor count is available; the simulation forecast is shown.'
    return {'status': 'experimental', 'synthetic': True, 'real_world_accuracy_validated': False,
            'model_id': model['model_id'], 'room_id': room, 'timezone': 'Africa/Johannesburg',
            'issued_at': stamp(now), 'horizon_days': days, 'interval_seconds': STEP,
            'message': message, 'training': model['training_summary'],
            'anchor_requested': anchor, 'anchor_applied': observation is not None,
            'sensor_anchor': observation, 'points': points,
            'uncertainty': 'Conditional model ranges only; simulation assumptions, measurement error '
                           'and uncertainty in fitted parameters are not included.',
            'anchoring_method': 'Heuristic log-scale residual from an instantaneous count; '
                                'AR(1) decay toward the simulated half-hour mean. No parameters are refitted.'}
