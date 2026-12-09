"""Prospective, append-only forecast comparisons with recorded sensor counts.

Sensor agreement measures prediction error against the doorway ledger, not the
physical accuracy of that ledger. No fitting, review changes or historical
forecast reconstruction is performed here.
"""
import csv
import hashlib
import io
import json
import math
from pathlib import Path
import sqlite3
import time

from occupancy_counter.hardware.store import ClosingConnection
from .collection import encoded, finite, stamp, timestamp

STEP = 300
GRACE = 15
MIN_SLOTS = 30
MIN_ARCHIVE_LEAD = 15
ALGORITHMS = ('last_value', 'daily_seasonal')


def metric(rows):
    errors = [r['prediction']-r['actual'] for r in rows]
    if not errors:
        return dict(n=0, mae=None, rmse=None, bias=None)
    scale = max(map(abs, errors))
    normalized = [e/scale for e in errors] if scale else errors
    return dict(n=len(errors), mae=scale*(math.fsum(map(abs, normalized))/len(errors)),
                rmse=scale*(math.hypot(*normalized)/math.sqrt(len(errors))),
                bias=scale*(math.fsum(normalized)/len(errors)))


class LiveEvaluation:
    def __init__(self, root):
        self.path = Path(root)/'data/analytics/forecast_evaluation.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.last_tick = None
        self.last_error = None
        self.forecast_code_sha256 = hashlib.sha256(
            Path(__file__).parents[1].joinpath('ui/analytics.py').read_bytes()).hexdigest()
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS predictions(
                    prediction_id TEXT PRIMARY KEY, room TEXT NOT NULL,
                    algorithm TEXT NOT NULL, issue_bucket INTEGER NOT NULL,
                    issued_at REAL NOT NULL, start REAL NOT NULL, end REAL NOT NULL,
                    prediction REAL NOT NULL, stream_id TEXT NOT NULL,
                    lead_minutes REAL NOT NULL, provenance TEXT NOT NULL,
                    UNIQUE(room,algorithm,issue_bucket,end),
                    CHECK(issued_at<=start AND start<end));
                CREATE INDEX IF NOT EXISTS predictions_scope ON predictions(room,algorithm,issued_at);
                CREATE INDEX IF NOT EXISTS predictions_end ON predictions(end);
                CREATE TABLE IF NOT EXISTS outcomes(
                    prediction_id TEXT PRIMARY KEY REFERENCES predictions(prediction_id),
                    scored_at REAL NOT NULL, status TEXT NOT NULL, actual REAL,
                    slots INTEGER NOT NULL, flagged_slots INTEGER NOT NULL,
                    provenance TEXT NOT NULL);
                CREATE TRIGGER IF NOT EXISTS predictions_no_update BEFORE UPDATE ON predictions
                    BEGIN SELECT RAISE(ABORT,'Issued predictions are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS predictions_no_delete BEFORE DELETE ON predictions
                    BEGIN SELECT RAISE(ABORT,'Issued predictions are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS outcomes_no_update BEFORE UPDATE ON outcomes
                    BEGIN SELECT RAISE(ABORT,'Recorded comparisons are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS outcomes_no_delete BEFORE DELETE ON outcomes
                    BEGIN SELECT RAISE(ABORT,'Recorded comparisons are immutable'); END;
            ''')

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        return db

    def issue(self, analytics, room, algorithm, now, *, saved_at=None):
        bucket = int(now//STEP)*STEP
        with self.connect() as db:
            if db.execute('SELECT 1 FROM predictions WHERE room=? AND algorithm=? AND issue_bucket=? LIMIT 1',
                          (room, algorithm, bucket)).fetchone():
                return
        forecast = analytics.forecast(room, 'sensor', algorithm, now)
        if not forecast['points'] or analytics.collection is None:
            return
        # Production uses the actual clock after generation. An injected clock is
        # used only by deterministic tests; no request can supply an issue time.
        saved_at = time.time() if saved_at is None else saved_at
        if saved_at < now:
            raise ValueError('Forecast storage time cannot precede its information cutoff.')
        cutoff = timestamp(forecast['baseline_observed_at']) if forecast.get('baseline_observed_at') else bucket
        baseline = forecast.get('baseline_count')
        with analytics.collection.connect() as db:
            origin = db.execute('SELECT o.id,o.stream_id,o.observed_at,o.ingested_at,s.session '
                                'FROM observations o JOIN streams s USING(stream_id) '
                                'WHERE s.room=? AND s.source=\'sensor\' AND o.observed_at<=? AND o.ingested_at<=? '
                                'AND (? IS NULL OR o.count=?) '
                                'ORDER BY o.observed_at DESC,o.id DESC LIMIT 1',
                                (room, min(now,cutoff+.001), now, baseline, baseline)).fetchone()
        if origin is None:
            return
        provenance = encoded(dict(policy='prospective-sensor-v1', information_cutoff=stamp(now),
                                  forecast_code_sha256=self.forecast_code_sha256,
                                  origin_observation_id=origin['id'], origin_observed_at=stamp(origin['observed_at']),
                                  origin_session=origin['session'], reason_code=forecast['reason_code'],
                                  baseline_age_seconds=forecast.get('baseline_age_seconds'),
                                  baseline_observed_at=forecast.get('baseline_observed_at'),
                                  baseline_count=baseline,
                                  prediction_basis='five_minute_mean_people', independent_truth=False))
        with self.connect() as db:
            for point in forecast['points']:
                end = timestamp(point['time'])
                start = end-STEP
                value = point['count']
                # Never archive an estimate for an interval which already began.
                if start < saved_at+MIN_ARCHIVE_LEAD or not finite(value) or value < 0:
                    continue
                pid = hashlib.sha256(encoded([room, algorithm, bucket, end]).encode()).hexdigest()[:32]
                db.execute('INSERT OR IGNORE INTO predictions VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (pid, room, algorithm, bucket, saved_at, start, end, value,
                            origin['stream_id'], (end-saved_at)/60, provenance))

    def settle(self, analytics, now):
        if analytics.collection is None:
            return
        with self.connect() as db:
            pending = db.execute('SELECT p.* FROM predictions p LEFT JOIN outcomes o USING(prediction_id) '
                                 'WHERE o.prediction_id IS NULL AND p.end+?<=? ORDER BY p.end', (GRACE, now)).fetchall()
        # Many issue origins share the same target period. Read each period once.
        cache = {}
        for prediction in pending:
            key = (prediction['room'], prediction['start'], prediction['end'])
            if key not in cache:
                with analytics.collection.connect() as db:
                    raw = db.execute('SELECT o.* FROM observations o JOIN streams s USING(stream_id) '
                                     'WHERE s.room=? AND s.source=\'sensor\' AND o.observed_at>=? AND o.observed_at<? '
                                     'AND o.ingested_at<=? ORDER BY o.observed_at,o.id', (*key, now)).fetchall()
                cache[key] = raw
            raw = cache[key]
            valid = [r for r in raw if finite(r['count']) and r['count'] >= 0
                     and finite(r['ingested_at']) and r['observed_at'] <= r['ingested_at'] <= now]
            streams = sorted({r['stream_id'] for r in valid})
            slots = {r['slot']: r for r in valid}
            flags = sum(bool(json.loads(r['quality_flags'])) for r in slots.values())
            status, actual = 'scored', None
            if len(streams) > 1 or (streams and streams != [prediction['stream_id']]):
                status = 'source_changed'
            elif len(slots) != len(valid):
                status = 'ambiguous_slots'
            elif len(slots) < MIN_SLOTS:
                status = 'insufficient_coverage'
            else:
                maximum = max(r['count'] for r in slots.values())
                actual = maximum*(math.fsum(r['count']/maximum for r in slots.values())/len(slots)) if maximum else 0.0
            provenance = encoded(dict(observation_ids=[r['id'] for r in valid], stream_ids=streams,
                                      quality_flags=sorted({flag for r in valid for flag in json.loads(r['quality_flags'])}),
                                      required_slots=MIN_SLOTS, target='five_minute_mean_people',
                                      comparison_basis='recorded_sensor_counts', independent_truth=False))
            with self.connect() as db:
                db.execute('INSERT OR IGNORE INTO outcomes VALUES(?,?,?,?,?,?,?)',
                           (prediction['prediction_id'], now, status, actual, len(slots), flags, provenance))

    def tick(self, analytics, now=None):
        cutoff = time.time() if now is None else now
        try:
            if analytics.collection is not None:
                with analytics.collection.connect() as db:
                    rooms = [r[0] for r in db.execute("SELECT DISTINCT room FROM streams WHERE source='sensor'")]
                for room in rooms:
                    for algorithm in ALGORITHMS:
                        self.issue(analytics, room, algorithm, cutoff, saved_at=cutoff if now is not None else None)
            self.settle(analytics, cutoff)
            self.last_tick = cutoff
            self.last_error = None
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
            self.last_error = 'Automatic scoring interrupted; saved forecasts and observations are retained.'

    def rows(self, room, algorithm, start, now):
        with self.connect() as db:
            return [dict(r) for r in db.execute('SELECT p.*,o.status,o.actual,o.slots,o.flagged_slots,o.scored_at '
                'FROM predictions p LEFT JOIN outcomes o USING(prediction_id) '
                'WHERE p.room=? AND p.algorithm=? AND p.issued_at>=? AND p.issued_at<=? '
                'ORDER BY p.issued_at,p.end', (room, algorithm, start, now))]

    def report(self, room, source, algorithm, hours, now):
        if source != 'sensor':
            return dict(supported=False, automatic=False)
        rows = self.rows(room, algorithm, now-hours*3600, now)
        scored = [r for r in rows if r['status'] == 'scored' and r['scored_at'] <= now]
        clean = [r for r in scored if not r['flagged_slots']]
        skipped = [r for r in rows if r['status'] and r['status'] != 'scored' and r['scored_at'] <= now]
        return dict(supported=True, automatic=True, source='sensor', algorithm=algorithm,
                    status='unavailable' if self.last_error else 'scoring' if scored else 'waiting',
                    error=self.last_error, comparison_basis='recorded_sensor_counts', independent_truth=False,
                    scored_pairs=len(scored), unique_target_periods=len({r['start'] for r in scored}),
                    pending_pairs=len(rows)-len(scored)-len(skipped), skipped_pairs=len(skipped),
                    flagged_pairs=len(scored)-len(clean), sensor_agreement=metric(scored),
                    unflagged_sensor_agreement=metric(clean),
                    skipped_reasons={s:sum(r['status']==s for r in skipped) for s in sorted({r['status'] for r in skipped})},
                    issue_every_seconds=STEP, required_slots=MIN_SLOTS, settle_delay_seconds=GRACE,
                    last_issued_at=stamp(rows[-1]['issued_at']) if rows else None,
                    latest=[dict(prediction_id=r['prediction_id'], issued_at=stamp(r['issued_at']),
                                 start=stamp(r['start']), end=stamp(r['end']), prediction=r['prediction'],
                                 actual=r['actual'] if r['scored_at'] is not None and r['scored_at']<=now else None,
                                 status=r['status'] if r['scored_at'] is not None and r['scored_at']<=now else 'pending',
                                 flagged_slots=r['flagged_slots'], slots=r['slots'], lead_minutes=round(r['lead_minutes'],1))
                            for r in rows[-30:]],
                    note='Forecasts are archived automatically before future five-minute periods. '
                         'MAE/RMSE compare with later sensor-derived mean occupancy, including labelled warnings. '
                         'They do not establish physical sensor accuracy. Missing coverage or changed count sessions stay unscored.')

    def export_csv(self, room, algorithm, hours, now):
        output = io.StringIO(newline='')
        fields = ('prediction_id','room','algorithm','issued_at','start','end','prediction','actual',
                  'status','slots','flagged_slots','lead_minutes','comparison_basis','independent_truth')
        writer = csv.DictWriter(output, fieldnames=fields)
        writer.writeheader()
        for row in self.rows(room, algorithm, now-hours*3600, now):
            settled = row['scored_at'] is not None and row['scored_at'] <= now
            row.update(issued_at=stamp(row['issued_at']),start=stamp(row['start']),end=stamp(row['end']),
                       status=row['status'] if settled else 'pending',actual=row['actual'] if settled else None,
                       comparison_basis='recorded_sensor_counts', independent_truth=False)
            writer.writerow({key:row[key] for key in fields})
        return output.getvalue().encode('utf-8')
