"""Local numeric history and transparent baseline forecasts; no model training."""
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
import sqlite3
import threading
import time
import math

from occupancy_counter.hardware.store import ClosingConnection, ReadOnlyStore


def stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')


def number(value):
    """SQLite and JSON must never receive bools, strings, NaN or infinity as counts."""
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def valid_count(value):
    return number(value) and value >= 0


def valid_name(value):
    return isinstance(value, str) and bool(value.strip()) and len(value) <= 128


def valid_time(value):
    if not number(value):
        raise ValueError('Choose a finite numeric history timestamp.')
    try:
        # Every supported report/forecast window must also be representable in UTC.
        stamp(value - 7 * 86400)
        stamp(value + 1800)
    except (OverflowError, OSError, ValueError) as exc:
        raise ValueError('Choose a representable history timestamp.') from exc
    return value


def mean(values):
    # Nonnegative finite inputs can still overflow an ordinary sum.
    maximum = max(values)
    return maximum * (math.fsum(v / maximum for v in values) / len(values)) if maximum else 0.0


def valid_sample(row):
    return (valid_count(row['count']) and number(row['observed'])
            and row['source'] in ('ai', 'sensor') and row['usable'] in (0, 1))


def check_selection(room, source, algorithm):
    if not valid_name(room):
        raise ValueError('Choose a valid room.')
    if algorithm not in ('last_value', 'daily_seasonal') or source not in ('ai', 'sensor'):
        raise ValueError('Choose a supported source and prediction algorithm.')


class Analytics:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / 'data/analytics/history.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.execute('CREATE TABLE IF NOT EXISTS samples (room TEXT NOT NULL, source TEXT NOT NULL, bucket INTEGER NOT NULL, observed REAL NOT NULL, count REAL NOT NULL, usable INTEGER NOT NULL, session TEXT, PRIMARY KEY(room,source,bucket))')
        self.stop_event = threading.Event()
        self.thread = None
        self.last_error = None
        self.collection = None
        self.collection_error = None
        self.automatic_review = None
        try:
            from occupancy_counter.forecasting.collection import CollectionHistory
            self.collection = CollectionHistory(root)
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            self.collection_error = 'Forecast history recording unavailable; check local storage and operating hours.'
        self.evaluation = None
        self.evaluation_error = None
        try:
            from occupancy_counter.forecasting.live_evaluation import LiveEvaluation
            self.evaluation = LiveEvaluation(root)
        except (OSError, sqlite3.Error, ValueError):
            self.evaluation_error = 'Automatic forecast scoring is unavailable; check local storage.'

    def connect(self):
        db = sqlite3.connect(self.path, timeout=2, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        return db

    def record(self, camera, sensors, now=None):
        now = valid_time(time.time() if now is None else now)
        if self.collection is not None:
            try:
                self.collection.record(camera, sensors, now)
                self.collection_error = None
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
                self.collection_error = 'Forecast history recording interrupted; existing observations are retained.'
        rows = []
        age = camera.get('frame_age_seconds')
        settings = camera.get('settings')
        room_id = settings.get('room_id', 'room-1') if isinstance(settings, dict) else None
        if (camera.get('status') == 'running' and number(camera.get('frame_index'))
                and camera['frame_index'] > 0 and number(age) and 0 <= age <= 5
                and valid_name(room_id) and valid_count(camera.get('occupancy'))):
            observed = now - age
            rows.append((room_id, 'ai', int(observed // 5), observed, float(camera['occupancy']), 1,
                         camera.get('started_at') if valid_name(camera.get('started_at')) else None))
        for room in sensors.get('rooms', []):
            if not valid_name(room.get('room_id')):
                continue
            nodes = [node for node in sensors.get('devices', []) if node.get('room_id') == room['room_id']]
            fresh = sensors.get('receiver_online') is True and nodes and all(
                node.get('online') is True and number(node.get('age_seconds')) and 0 <= node['age_seconds'] <= 30
                for node in nodes)
            if fresh and valid_count(room.get('count')):
                usable = room.get('status') == 'ready'
                rows.append((room['room_id'], 'sensor', int(now // 5), now, float(room['count']), int(usable), None))
        if rows:
            with self.connect() as db:
                db.executemany('INSERT OR IGNORE INTO samples VALUES (?,?,?,?,?,?,?)', rows)

    def start(self, engine):
        if self.thread is not None:
            return
        def collect():
            from .sensors import sensor_snapshot
            while not self.stop_event.is_set():
                try:
                    self.collect_once(engine.snapshot(), sensor_snapshot(self.root))
                    self.last_error = None
                except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
                    self.last_error = 'History recording interrupted; check local storage.'
                self.stop_event.wait(5)
        self.thread = threading.Thread(target=collect, name='tablepulse-analytics', daemon=True)
        self.thread.start()

    def collect_once(self, camera, sensors, now=None):
        """Collect, archive future forecasts and settle outcomes without a UI visit."""
        self.record(camera, sensors, now)
        if self.automatic_review is not None:
            self.automatic_review.tick(now)
        if self.evaluation is not None:
            self.evaluation.tick(self, now)
        if self.collection is not None:
            self.collection.maybe_export(now)

    def evaluation_report(self, room, source, algorithm, hours, now):
        if source != 'sensor':
            return {'supported': False, 'automatic': False}
        try:
            if self.evaluation is not None:
                return self.evaluation.report(room, source, algorithm, hours, now)
        except (OSError, sqlite3.Error, ValueError, TypeError, OverflowError):
            pass
        return {'supported': True, 'automatic': True, 'status': 'unavailable',
                'error': self.evaluation_error or 'Automatic scoring is unavailable; saved predictions are retained.'}

    def download_evaluation(self, room, algorithm, hours=24, now=None):
        check_selection(room, 'sensor', algorithm)
        if type(hours) is not int or hours not in (1, 6, 24, 168):
            raise ValueError('Choose a supported time range.')
        if self.evaluation is None:
            raise ValueError('Automatic forecast scoring storage is unavailable.')
        return self.evaluation.export_csv(room, algorithm, hours, valid_time(time.time() if now is None else now))

    def stop(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=3)
        if self.collection is not None:
            self.collection.stop()

    def collection_status(self, room, source, now=None):
        check_selection(room, source, 'last_value')
        if self.collection is not None:
            try:
                result = self.collection.summary(room, source, now)
                if self.collection_error:
                    result.update(status='unavailable', message=self.collection_error)
                return result
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, OverflowError):
                pass
        return {'status': 'unavailable', 'message': self.collection_error or 'Forecast history unavailable; check local storage.',
                'export_available': False, 'fit_ready': False, 'source_quality_verified': False}

    def download_history(self, room, source):
        check_selection(room, source, 'last_value')
        if self.collection is None:
            raise ValueError('Forecast history recording is unavailable.')
        return self.collection.download(room, source)

    def apply_reviews(self, samples, room, start, end, now):
        if self.collection is None:
            return
        accepted = self.collection.reviewed_slots(room, 'sensor', start, end, now)
        for row in samples:
            review = accepted.get(int(row['observed'] // 5)) if row['source'] == 'sensor' else None
            if review is not None and review['count'] == row['count']:
                row.update(usable=int(review['effective_quality_ok']),operator_review_id=review['operator_review_id'],
                           automatic_review_id=review.get('automatic_review_id'),
                           operator_rejection_id=review.get('operator_rejection_id'))

    def report(self, room='room-1', hours=24, algorithm='last_value', source='ai', now=None):
        check_selection(room, source, algorithm)
        if type(hours) is not int or hours not in (1, 6, 24, 168):
            raise ValueError('Choose a supported time range.')
        now = valid_time(time.time() if now is None else now)
        step = 60 if hours <= 6 else 300 if hours == 24 else 1800
        end = int(now // step) * step
        start = end - hours * 3600
        with self.connect() as db:
            stored = [dict(r) for r in db.execute('SELECT * FROM samples WHERE room=? AND observed>=? AND observed<=? ORDER BY observed', (room, start, now))]
        samples = [row for row in stored if valid_sample(row)]
        excluded = len(stored) - len(samples)
        self.apply_reviews(samples, room, start, now + .001, now)
        groups = defaultdict(list)
        for row in samples:
            groups[(int(row['observed'] // step) * step, row['source'])].append(row)
        series = []
        for t in range(start, end + 1, step):
            point = {'time': stamp(t), 'ai': None, 'sensor': None, 'sensor_uncertain': False}
            for kind in ('ai', 'sensor'):
                found = groups[(t, kind)]
                if found:
                    point[kind] = round(mean([r['count'] for r in found]), 2)
                    if kind == 'sensor':
                        point['sensor_uncertain'] = any(not r['usable'] for r in found)
            series.append(point)
        events, event_error = [], None
        try:
            with ReadOnlyStore(self.root / 'data/hardware/tablepulse.sqlite3').connect() as db:
                events = [dict(r) for r in db.execute('SELECT e.direction,e.server_received_at_utc FROM door_events e JOIN doors d USING(door_id) WHERE d.room_id=? AND e.server_received_at_utc>=? AND e.server_received_at_utc<=? ORDER BY e.rowid', (room, stamp(start), stamp(now)))]
        except (sqlite3.Error, OSError):
            event_error = 'Sensor event history unavailable.'
        flow = {t: {'time': stamp(t), 'entries': 0, 'exits': 0} for t in range(start, end + 1, step)}
        try:
            for event in events:
                received = datetime.fromisoformat(event['server_received_at_utc'].replace('Z', '+00:00'))
                if received.utcoffset() is None or event['direction'] not in ('ENTER', 'EXIT'):
                    raise ValueError('Invalid stored sensor event.')
                t = int(received.timestamp() // step) * step
                if t in flow:
                    flow[t]['entries' if event['direction'] == 'ENTER' else 'exits'] += 1
        except (ValueError, TypeError, OverflowError, OSError):
            event_error = 'Sensor event history unavailable: an invalid stored timestamp or direction needs review.'
        selected = [r for r in samples if r['source'] == source and r['usable']]
        # The final chart point is an ongoing bin, not a missing complete interval.
        total_bins = len(series) - 1
        covered = sum(p[source] is not None and (source != 'sensor' or not p['sensor_uncertain']) for p in series[:-1])
        forecast = self.forecast(room, source, algorithm, now)
        collection = self.collection_status(room, source, now)
        if forecast['reason_code'] == 'QUALITY_FLAGS' and collection.get('quality_issues'):
            forecast['message'] += ' ' + ' '.join(collection['quality_issues'])
        # Help operators find their recording without silently changing sources.
        current = [r for r in samples if now - 1800 <= r['observed'] <= now]
        other_source = 'sensor' if source == 'ai' else 'ai'
        if (not forecast['points'] and not any(r['source'] == source for r in current)
                and any(r['source'] == other_source for r in current)):
            name = 'AI camera' if source == 'ai' else 'Doorway sensor'
            other_name = 'Doorway sensor' if other_source == 'sensor' else 'AI camera'
            forecast.update(suggested_source=other_source,
                            message=f'No recent {name} readings. {other_name} readings were recorded; '
                                    f'select {other_name} under Source to check their forecast readiness.')
        values = [r['count'] for r in selected]
        return {'room_id': room, 'hours': hours, 'bin_seconds': step, 'generated_at': stamp(now),
                'series': series, 'flow': list(flow.values()), 'event_history_available': event_error is None,
                'summary': {'mean': round(mean(values), 2) if values else None,
                            'peak': max(values) if values else None, 'samples': len(selected),
                            'operator_reviewed_samples': sum(bool(r.get('operator_review_id')) for r in selected),
                            'automatically_approved_samples': sum(bool(r.get('automatic_review_id')) for r in selected),
                            'coverage_percent': round(covered/total_bins*100, 1),
                            'entries': sum(v['entries'] for v in flow.values()) if event_error is None else None,
                            'exits': sum(v['exits'] for v in flow.values()) if event_error is None else None},
                'forecast': forecast, 'collection': collection,
                'evaluation': self.evaluation_report(room, source, algorithm, hours, now),
                'recording_error': self.last_error, 'event_error': event_error,
                'excluded_samples': excluded,
                'history_warning': 'Invalid numeric history rows were excluded; review local storage.' if excluded else None,
                'notes': ['Occupancy bins are averages of stored readings; empty bins are gaps.',
                          'Coverage counts complete history bins; the ongoing chart bin is excluded.',
                          'Sensor activity uses laptop receipt time. Zero events is not zero occupancy.',
                          'Forecasts use the selected baseline; forecast errors and camera count errors are measured separately.']}

    def forecast(self, room, source, algorithm, now):
        # Forecast bins use only completed five-minute windows available at issue time.
        check_selection(room, source, algorithm)
        now = valid_time(now)
        step = 300
        issue = int(now // step)*step
        with self.connect() as db:
            observed_rows = [dict(r) for r in db.execute('SELECT * FROM samples WHERE room=? AND source=? AND observed>=? AND observed<? ORDER BY observed,bucket', (room, source, issue-90000, issue)) if valid_sample(r)]
        if source == 'sensor':
            self.apply_reviews(observed_rows, room, issue - 90000, issue, now)
        rows = [r for r in observed_rows if r['usable']]
        bins = defaultdict(list)
        for r in rows:
            bins[int(r['observed']//step)*step].append(r)
        # Count distinct observation slots, not duplicate collection keys. Unknown or
        # mixed AI sessions cannot establish an uninterrupted forecasting window.
        means = {}
        for t, rs in bins.items():
            if source == 'ai' and (not all(valid_name(r['session']) for r in rs)
                                   or len({r['session'] for r in rs}) != 1):
                continue
            slots = {}
            for row in rs:
                slots.setdefault(int(row['observed'] // 5), row['count'])
            if len(slots) >= 30:
                means[t] = mean(list(slots.values()))
        times = [issue + (i+1)*step for i in range(6)]
        recent = [r for r in observed_rows if r['observed'] >= issue - 1800]
        recent_sessions = {r['session'] for r in rows if issue-1800 <= r['observed'] < issue}
        covered_bins = sum(issue-i*step in means for i in range(1, 7))
        excluded = sum(not r['usable'] for r in recent)
        recent_bins = []
        for start in range(issue - 1800, issue, step):
            recorded = [r for r in recent if start <= r['observed'] < start + step]
            usable_slots = {int(r['observed'] // 5) for r in recorded if r['usable']}
            recent_bins.append({'start': stamp(start), 'end': stamp(start + step),
                                'usable_slots': len(usable_slots), 'required_slots': 30,
                                'excluded_observations': sum(not r['usable'] for r in recorded),
                                'covered': start in means})
        result = {'algorithm': algorithm, 'source': source, 'status': 'collecting', 'points': [],
                  'issued_at': stamp(issue), 'bin_seconds': step, 'point_time': 'interval_end', 'timezone': 'UTC',
                  'horizon_minutes': 30, 'validated': False, 'mae': None, 'rmse': None,
                  'reason_code': 'RECENT_COVERAGE',
                  'readiness': {'covered_bins': covered_bins, 'required_bins': 6,
                                'observations': len(recent), 'excluded_observations': excluded,
                                'operator_reviewed_observations': sum(bool(r.get('operator_review_id')) for r in recent),
                                'automatically_approved_observations': sum(bool(r.get('automatic_review_id')) for r in recent),
                                'window_start': stamp(issue - 1800), 'window_end': stamp(issue),
                                'recent_bins': recent_bins},
                  'message': f'History coverage: {covered_bins}/6 completed five-minute periods. '
                             'Each period needs at least 30 valid readings, sampled every five seconds. '
                             'Keep the selected source running until all six periods are covered.'}
        if covered_bins < 6:
            if source == 'sensor' and algorithm == 'last_value':
                # Keep forecasting from the last accepted count when current
                # sensor readings are flagged. Its age is explicit; excluded
                # history stays excluded and is never turned into live truth.
                # Completed rows already include saved review decisions. Apply
                # those same decisions to the ongoing bin before choosing the
                # latest eligible count; raw usable=0 can be explicitly accepted.
                with self.connect() as db:
                    current = [dict(r) for r in db.execute(
                        'SELECT * FROM samples WHERE room=? AND source=? '
                        'AND observed>=? AND observed<=?', (room, source, issue, now))]
                self.apply_reviews(current, room, issue, now+.001, now)
                latest = max((r for r in observed_rows + current
                              if r['observed'] >= now-86400 and r['usable'] and valid_sample(r)),
                             key=lambda r: (r['observed'], r['bucket']), default=None)
                if latest is not None:
                    age = max(0, now-latest['observed'])
                    fresh = age <= 30
                    result.update(status='provisional',
                                  reason_code='LIVE_COUNT_BASELINE' if fresh else 'LAST_ACCEPTED_COUNT_BASELINE',
                                  issued_at=stamp(now), baseline_observed_at=stamp(latest['observed']),
                                  baseline_count=latest['count'], baseline_age_seconds=round(age, 1),
                                  baseline_is_fresh=fresh,
                                  baseline_operator_review_id=latest.get('operator_review_id'),
                                  baseline_automatic_review_id=latest.get('automatic_review_id'),
                                  points=[{'time': stamp(t), 'count': round(latest['count'], 2)} for t in times],
                                  message='Provisional last-value baseline from the latest accepted doorway count. '
                                          f'History coverage is {covered_bins}/6 completed periods; '
                                          'uncertain readings remain excluded and forecast accuracy is not yet measured.')
                    if not fresh:
                        result['message'] += (f' The accepted count is {round(age)} seconds old; '
                                              'flagged or unavailable live readings do not replace it.')
                    return result
            if not recent:
                name = 'AI camera' if source == 'ai' else 'doorway sensor'
                result.update(reason_code='NO_RECENT_READINGS',
                              message=f'No recent {name} readings. '
                                      + ('Open camera settings and start the camera. ' if source == 'ai'
                                         else 'Open Doorway sensors and check the node connection. ')
                                      + 'Record through six completed five-minute periods; each needs at least '
                                        '30 valid readings. Coverage: 0/6.')
            elif excluded:
                result.update(status='blocked', reason_code='QUALITY_FLAGS',
                              message=f'Forecast paused: {excluded} of {len(recent)} readings in the last '
                                      '30 completed minutes were marked uncertain. Resolve source-quality '
                                      f'warnings, then collect usable history ({covered_bins}/6 covered bins).')
            elif source == 'ai' and recent and (len(recent_sessions) != 1 or not all(valid_name(s) for s in recent_sessions)):
                result.update(status='blocked', reason_code='CAMERA_SESSION',
                              message='Collect 30 minutes within one known camera session before forecasting.')
            return result
        if source == 'ai' and len(recent_sessions) != 1:
            result.update(status='blocked', reason_code='CAMERA_SESSION',
                          message='Collect 30 minutes within one camera session before forecasting.')
            return result
        if algorithm == 'last_value':
            predicted = [means[issue-step]]*6
            result['message'] = 'Last-value baseline: the latest complete bin is held constant for 30 minutes.'
        else:
            # Point timestamps label interval ends; means are keyed by interval starts.
            matching = [t - step - 86400 for t in times]
            if not all(t in means for t in matching):
                result['reason_code'] = 'PRIOR_DAY_COVERAGE'
                result['message'] = 'Daily seasonal baseline needs the matching six bins from the previous day, plus recent coverage.'
                return result
            prior_sessions = {r['session'] for r in rows if issue-86400 <= r['observed'] < issue-86400+1800}
            if source == 'ai' and len(prior_sessions) != 1:
                result['message'] = 'Daily seasonal baseline needs matching prior-day bins within one camera session.'
                return result
            predicted = [means[t] for t in matching]
            result['message'] = 'Daily seasonal baseline: repeat matching five-minute bins from 24 hours earlier (UTC).'
        result.update(status='provisional', reason_code=None)
        if result['readiness']['automatically_approved_observations']:
            result['message']+=' Historical periods passed automatic technical checks; those checks do not establish physical validation.'
        result['points'] = [{'time': stamp(t), 'count': round(value,2)} for t,value in zip(times,predicted)]
        return result
