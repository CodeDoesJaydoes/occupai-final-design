"""Scoped operator adjudications over immutable recorded observations."""
import json
import math
from pathlib import Path
import sqlite3


REVIEWABLE = ('PHYSICAL_COUNTING_UNVALIDATED', 'COUNTING_UNVALIDATED:',
              'POSSIBLE_MISSED_CROSSINGS:', 'SENSOR_QUALITY:', 'NODE_FAULT:',
              'ACTIVE_SENSOR_CONFIG_UNCONFIRMED', 'LEDGER_UNCERTAIN')


def validate_flags(flags):
    if (not isinstance(flags, list) or not flags or len(flags) > 32
            or any(not isinstance(f, str) or len(f) > 128 or not any(
                f.startswith(p) if p.endswith(':') else f == p for p in REVIEWABLE) for f in flags)
            or len(set(flags)) != len(flags)):
        raise ValueError('Choose explicit advisory sensor flags; invalid counts and lost events cannot be overridden.')


def load_reviews(root, as_of, room=None, source=None):
    path = Path(root) / 'data/analytics/planning.sqlite3'
    if not path.is_file():
        return []
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute("SELECT * FROM records WHERE kind='review' AND known_at<=? AND recorded_at<=? "
                          'ORDER BY revision', (as_of, as_of)).fetchall()
    finally:
        db.close()
    latest = {row['record_id']: dict(row) for row in rows}
    saved = [dict(row, data=json.loads(row['data'])) for row in latest.values()
            if row['active'] and (room is None or row['room'] == room)
            and (source is None or row['source'] == source)]
    from .standing_acceptance import standing_reviews
    return saved + standing_reviews(root, as_of, room, source)


def adjudicate(observation, reviews):
    row = dict(observation)
    row.update(effective_quality_ok=bool(row['quality_ok']), operator_review_id=None,automatic_review_id=None,
               operator_rejection_id=None,
               quality_available_at=row['ingested_at'])
    if type(row['count']) not in (int, float) or not math.isfinite(row['count']) or row['count'] < 0:
        row['effective_quality_ok'] = False
        return row
    matches = [r for r in reviews if r['source'] == 'sensor' and r['target'] == 'people_present'
               and r['valid_from'] <= row['observed_at'] < r['valid_to']
               and row['stream_id'] in r['data'].get('stream_ids', [])
               and 'counts' in r['data'].get('domains', ['counts'])]
    # Human decisions take precedence over background technical approvals.
    human=[r for r in matches if r['data'].get('operator_attested') is True]
    explicit=[r for r in human if r['data'].get('review_method') != 'standing_operator_policy']
    if human:matches=explicit or human
    else:matches=[r for r in matches if r['data'].get('review_method')=='automatic']
    rejected=[r for r in matches if r['data'].get('accepted') is False]
    if rejected:
        review=rejected[-1]
        row.update(effective_quality_ok=False,operator_rejection_id=review['record_id'],
                   quality_available_at=max(row['ingested_at'],review['known_at'],review['recorded_at']))
        return row
    if row['quality_ok']:
        return row
    if len(matches) != 1:
        return row
    review = matches[0]
    flags = json.loads(row['quality_flags'])
    accepted = review['data'].get('accepted_quality_flags', [])
    if (flags and review['data'].get('accepted') is True
            and (review['data'].get('operator_attested') is True or review['data'].get('review_method')=='automatic')
            and set(flags) <= set(accepted)):
        row.update(effective_quality_ok=True, **{'automatic_review_id' if review['data'].get('review_method')=='automatic' else 'operator_review_id':review['record_id']},
                   quality_available_at=max(row['ingested_at'], review['known_at'], review['recorded_at']))
    return row
