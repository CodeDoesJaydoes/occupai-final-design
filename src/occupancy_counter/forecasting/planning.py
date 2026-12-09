"""Offline venue planning. Records, revisions and actually issued forecasts are immutable.

No collectors, fitting, cameras, hardware or online services are started here.
External knowledge is usable only after both its declared and local receipt clocks.
"""
from datetime import date, datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import math
from pathlib import Path
import threading
import re
import sqlite3
import time
import uuid
from zoneinfo import ZoneInfo

from occupancy_counter.hardware.store import ClosingConnection
from .collection import encoded, finite, stamp, timestamp
from .reviews import adjudicate, validate_flags

ZA = ZoneInfo('Africa/Johannesburg')
STEP = 1800
TARGETS = ('camera_visible_people', 'people_present', 'arrivals')
KINDS = ('event', 'hours', 'review', 'audit', 'occupancy_label', 'reservation', 'weather',
         'arrival', 'table', 'table_state', 'stay', 'queue', 'pos', 'settings')
IDENT = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')


def text(value, field, limit=500):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f'{field}: enter 1–{limit} characters.')
    return value.strip()


def optional_text(value, field, limit=500):
    if not isinstance(value, str) or len(value) > limit:
        raise ValueError(f'{field}: use up to {limit} characters.')
    return value.strip()


def number(value, field, minimum=0, maximum=1000000, integer=False):
    if not finite(value) or not minimum <= value <= maximum or (integer and type(value) is not int):
        raise ValueError(f'{field}: enter a finite {"integer" if integer else "number"} from {minimum} to {maximum}.')
    return value


def moment(value, field):
    try:
        result = timestamp(value)
        if result < 0 or result > 253402214400:
            raise ValueError()
        return result
    except (TypeError, ValueError, OverflowError, AttributeError):
        raise ValueError(f'{field}: use an ISO timestamp with an explicit timezone.') from None


def identifier(value, field):
    if not isinstance(value, str) or not IDENT.fullmatch(value):
        raise ValueError(f'{field}: use a short anonymous identifier (letters, numbers, . _ : -).')
    return value


def local_day(value):
    try:
        day = date.fromisoformat(value)
        if not 2000 <= day.year <= 2099:
            raise ValueError()
        return day
    except (ValueError, TypeError):
        raise ValueError('Use a local date between 2000 and 2099.') from None


def midnight(day):
    return datetime.combine(day, datetime.min.time(), ZA).timestamp()


def metric(rows, scale=None):
    """rows are matched finite {actual, point, lower80...}; undefined values stay null."""
    n = len(rows)
    if not n:
        return dict(n=0, mae=None, rmse=None, bias=None, mase=None, coverage80=None,
                    coverage95=None, width80=None, width95=None, interval_n=0)
    errors = [r['point'] - r['actual'] for r in rows]
    mae = math.fsum(abs(e) for e in errors) / n
    paired = [r for r in rows if r.get('lower80') is not None]
    return dict(n=n, mae=mae, rmse=math.sqrt(math.fsum(e * e for e in errors) / n),
                bias=math.fsum(errors) / n, mase=mae / scale if scale and scale > 0 else None,
                coverage80=sum(r['lower80'] <= r['actual'] <= r['upper80'] for r in paired) / len(paired) if paired else None,
                coverage95=sum(r['lower95'] <= r['actual'] <= r['upper95'] for r in paired) / len(paired) if paired else None,
                width80=math.fsum(r['upper80'] - r['lower80'] for r in paired) / len(paired) if paired else None,
                width95=math.fsum(r['upper95'] - r['lower95'] for r in paired) / len(paired) if paired else None,
                interval_n=len(paired))


class Planning:
    def __init__(self, root, collection=None):
        self.root = Path(root)
        self.collection = collection
        self.path = self.root / 'data/analytics/planning.sqlite3'
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.connect() as db:
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS records(
                    id INTEGER PRIMARY KEY,kind TEXT NOT NULL,record_id TEXT NOT NULL,
                    revision INTEGER NOT NULL,room TEXT NOT NULL,source TEXT NOT NULL,
                    regime TEXT NOT NULL,target TEXT NOT NULL,known_at REAL NOT NULL,
                    recorded_at REAL NOT NULL,valid_from REAL NOT NULL,valid_to REAL NOT NULL,
                    active INTEGER NOT NULL,data TEXT NOT NULL,sha256 TEXT NOT NULL,
                    UNIQUE(kind,record_id,revision));
                CREATE INDEX IF NOT EXISTS records_scope ON records(room,source,regime,target,recorded_at);
                CREATE TABLE IF NOT EXISTS forecasts(
                    forecast_id TEXT PRIMARY KEY,issue_group TEXT NOT NULL,room TEXT NOT NULL,
                    source TEXT NOT NULL,regime TEXT NOT NULL,target TEXT NOT NULL,
                    issued_at REAL NOT NULL,start REAL NOT NULL,model TEXT NOT NULL,data TEXT NOT NULL,
                    sha256 TEXT NOT NULL);
                CREATE INDEX IF NOT EXISTS forecasts_scope ON forecasts(room,source,regime,target,start);
                CREATE TRIGGER IF NOT EXISTS records_immutable_u BEFORE UPDATE ON records
                    BEGIN SELECT RAISE(ABORT,'Planning history is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS records_immutable_d BEFORE DELETE ON records
                    BEGIN SELECT RAISE(ABORT,'Planning history is append-only'); END;
                CREATE TRIGGER IF NOT EXISTS forecasts_immutable_u BEFORE UPDATE ON forecasts
                    BEGIN SELECT RAISE(ABORT,'Issued forecasts are immutable'); END;
                CREATE TRIGGER IF NOT EXISTS forecasts_immutable_d BEFORE DELETE ON forecasts
                    BEGIN SELECT RAISE(ABORT,'Issued forecasts are immutable'); END;
            ''')
        self._calendar = None
        self._calendar_lock = threading.Lock()

    def connect(self):
        db = sqlite3.connect(self.path, timeout=5, factory=ClosingConnection)
        db.row_factory = sqlite3.Row
        return db

    def calendar(self):
        with self._calendar_lock:
            return self._load_calendar()

    def _load_calendar(self):
        """Reuse the exact prepared, versioned official holiday/payday implementation."""
        if self._calendar is None:
            folder = self.root / 'forecast_packages/sarimax_20261027'
            if not (folder / 'tablepulse_forecast.py').is_file():
                return None
            import sys
            # The portable package imports its co-located schedule helper.
            module_name = 'tablepulse_planning_offline_calendar_' + hashlib.sha256(str(folder).encode()).hexdigest()[:12]
            spec = importlib.util.spec_from_file_location(module_name, folder / 'tablepulse_forecast.py')
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            sys.path.insert(0, str(folder))
            try:
                spec.loader.exec_module(module)
                self._calendar = module.Calendar(json.loads((folder / 'za_calendar.json').read_text()))
            finally:
                sys.path.remove(str(folder))
        return self._calendar

    @staticmethod
    def scope(room, source, regime, target):
        identifier(room, 'Room'); identifier(source, 'Source'); identifier(regime, 'Regime')
        if target not in TARGETS:
            raise ValueError('Choose visible people, people present, or arrivals as separate targets.')
        return room, source, regime, target

    def records(self, room, as_of, kind=None):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM records WHERE room=? AND known_at<=? AND recorded_at<=? '
                              'ORDER BY id', (room, as_of, as_of)).fetchall()
        current = {}
        for raw in rows:
            row = dict(raw)
            if kind and row['kind'] != kind:
                continue
            row['data'] = json.loads(row['data'])
            current[(row['kind'], row['record_id'])] = row
        return [r for r in current.values() if r['active']]

    def _validate(self, entry, now):
        if not isinstance(entry, dict):
            raise ValueError('Each imported record must be an object.')
        allowed = {'kind', 'record_id', 'revision', 'room', 'source', 'regime', 'target',
                   'known_at', 'valid_from', 'valid_to', 'active', 'data'}
        if set(entry) - allowed:
            raise ValueError('Unknown record fields; use the documented local contract.')
        kind = entry.get('kind')
        if kind not in KINDS:
            raise ValueError('Unknown input type.')
        room, source, regime, target = self.scope(entry.get('room', 'room-1'), entry.get('source', 'ai'),
                                                entry.get('regime', 'unreviewed'), entry.get('target', 'camera_visible_people'))
        rid = identifier(entry.get('record_id') or uuid.uuid4().hex, 'Record ID')
        rev = number(entry.get('revision', 1), 'Revision', 1, 1000000, True)
        known = moment(entry.get('known_at', stamp(now)), 'Known at')
        start = moment(entry.get('valid_from', stamp(now)), 'Valid from')
        end = moment(entry.get('valid_to', stamp(start + STEP)), 'Valid to')
        if known > now or end <= start or end - start > 366 * 86400:
            raise ValueError('Known-at cannot be future; validity must be positive and at most one year.')
        active = entry.get('active', True)
        if type(active) is not bool:
            raise ValueError('Active must be true or false.')
        data = entry.get('data')
        if not isinstance(data, dict):
            raise ValueError('Input data must be an object.')
        # Tombstones still retain the validated original data, scope and effective interval.
        self._validate_data(kind, data, start, end, known, now, target)
        if kind == 'review' and data.get('accepted_quality_flags'):
            if source != 'sensor' or target != 'people_present' or end > now:
                raise ValueError('Advisory-flag acceptance is limited to completed sensor people-present recordings.')
        return dict(kind=kind, record_id=rid, revision=rev, room=room, source=source, regime=regime,
                    target=target, known_at=known, recorded_at=now, valid_from=start, valid_to=end,
                    active=int(active), data=encoded(data))

    def _validate_data(self, kind, p, start, end, known, now, target):
        fields = {
            'event': ('title', 'category', 'evidence'),
            'hours': ('date', 'intervals', 'reason'),
            'review': ('reviewed_by', 'evidence', 'accepted', 'operator_attested', 'stream_ids', 'domains', 'accepted_quality_flags', 'review_method', 'policy_version'),
            'audit': ('manual_count', 'measured_count', 'reviewed_by', 'conditions', 'evidence'),
            'occupancy_label': ('mean_people', 'covered_seconds', 'review_id', 'evidence'),
            'reservation': ('party_size', 'status', 'evidence'),
            'weather': ('forecast_issued_at', 'temperature_c', 'rain_mm', 'location', 'provider', 'version'),
            'arrival': ('count', 'covered_seconds', 'review_id', 'evidence'),
            'table': ('table_id', 'section', 'seats', 'x', 'y', 'width', 'height'),
            'table_state': ('table_id', 'layout_record_id', 'layout_revision', 'occupied_seats', 'in_use', 'review_id', 'evidence'),
            'stay': ('table_id', 'started_at', 'ended_at', 'party_size', 'evidence'),
            'queue': ('joined_at', 'served_at', 'left_at', 'party_size', 'evidence'),
            'pos': ('transactions', 'refund_transactions', 'gross', 'refunds', 'items', 'currency', 'evidence'),
            'settings': ('capacity', 'people_per_staff', 'min_staff', 'max_staff', 'busy_threshold',
                         'stale_minutes', 'bias_threshold', 'bias_windows', 'pos_denominator')}
        if set(p) - set(fields[kind]):
            raise ValueError(f'Unknown {kind} fields; personal names/contact details are unnecessary.')
        for key in ('evidence',):
            if key in fields[kind]:
                if kind == 'review':optional_text(p.get(key, ''), key)
                else:text(p.get(key), key)
        if kind == 'event':
            text(p.get('title'), 'Event title', 120); text(p.get('category'), 'Category', 60)
        elif kind == 'hours':
            day = local_day(p.get('date'))
            if start != midnight(day) or end != midnight(day + timedelta(days=1)):
                raise ValueError('Exceptional hours validity must cover exactly its local calendar date.')
            intervals = p.get('intervals')
            if not isinstance(intervals, list) or len(intervals) > 8:
                raise ValueError('Hours are up to eight [start minute,end minute] pairs; [] means closed.')
            previous = -1
            for pair in intervals:
                if (not isinstance(pair, list) or len(pair) != 2 or any(type(v) is not int or v % 30 for v in pair)
                        or not 0 <= pair[0] < pair[1] <= 1440 or pair[0] < previous):
                    raise ValueError('Use ordered, non-overlapping half-hour opening windows.')
                previous = pair[1]
            text(p.get('reason'), 'Hours reason')
        elif kind == 'review':
            text(p.get('reviewed_by'), 'Human reviewer', 100)
            automatic=p.get('review_method')=='automatic'
            if automatic:
                from .automatic_review import POLICY_VERSION,automatic_flag
                if (p.get('operator_attested') is not False or p.get('policy_version')!=POLICY_VERSION
                        or type(p.get('accepted')) is not bool or not p.get('stream_ids')
                        or target!='people_present' or end>now
                        or any(not automatic_flag(f) for f in p.get('accepted_quality_flags',[]))):
                    raise ValueError('Automatic decisions require the bounded sensor policy and explicit provenance.')
            elif type(p.get('accepted')) is not bool or p.get('operator_attested') is not True:
                raise ValueError('An explicit operator source-quality attestation and acceptance decision are required.')
            domains = p.get('domains', ['counts'])
            if (not isinstance(domains, list) or not domains or len(set(domains)) != len(domains)
                    or any(d not in ('counts', 'arrivals', 'table_seats', 'duration', 'queue', 'pos') for d in domains)):
                raise ValueError('Choose explicit reviewed measurement domains.')
            streams = p.get('stream_ids', [])
            if not isinstance(streams, list) or len(streams) > 512 or len(set(streams)) != len(streams):
                raise ValueError('Choose distinct recorded stream IDs.')
            for value in streams:
                if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{24}', value):
                    raise ValueError('Use recorded stream IDs from Coverage.')
            if 'accepted_quality_flags' in p:
                validate_flags(p['accepted_quality_flags'])
                if not streams or 'counts' not in domains:
                    raise ValueError('Flag acceptance needs explicit recorded streams and the counts domain.')
        elif kind == 'audit':
            number(p.get('manual_count'), 'Manual count', integer=True)
            if p.get('measured_count') is not None:
                number(p['measured_count'], 'Measured count')
            text(p.get('reviewed_by'), 'Human counter', 100); text(p.get('conditions'), 'Conditions')
            if start > now or known < start:
                raise ValueError('Count audits must be observed before their knowledge time.')
        elif kind in ('occupancy_label', 'arrival'):
            if start % STEP or end - start != STEP or end > now:
                raise ValueError('Realised labels need a completed, aligned half-hour interval.')
            if kind == 'arrival' and target != 'arrivals' or kind == 'occupancy_label' and target == 'arrivals':
                raise ValueError('Arrivals and people-present/visible labels have different targets.')
            number(p.get('count' if kind == 'arrival' else 'mean_people'), 'Observed value', integer=kind == 'arrival')
            number(p.get('covered_seconds'), 'Covered seconds', 0, 1800, True)
            identifier(p.get('review_id'), 'Source review ID')
            if known < end:
                raise ValueError('Completed labels cannot be known before the interval ends.')
        elif kind == 'reservation':
            number(p.get('party_size'), 'Party size', 1, 10000, True)
            if p.get('status') not in ('booked', 'cancelled', 'seated', 'no_show', 'walk_in'):
                raise ValueError('Choose a booking, cancellation, seated, no-show or walk-in snapshot.')
            if p['status'] in ('seated', 'no_show', 'walk_in') and start > known:
                raise ValueError('Attendance outcomes cannot be known before the scheduled arrival.')
        elif kind == 'weather':
            issued = moment(p.get('forecast_issued_at'), 'Weather forecast issued at')
            if issued > known or issued > start:
                raise ValueError('Archived weather must be issued before knowledge time and forecast validity.')
            number(p.get('temperature_c'), 'Temperature', -80, 60)
            number(p.get('rain_mm'), 'Rain', 0, 2000)
            for key in ('location', 'provider', 'version'):
                text(p.get(key), key, 120)
        elif kind == 'table':
            identifier(p.get('table_id'), 'Table ID'); text(p.get('section'), 'Section', 80)
            number(p.get('seats'), 'Table seats', 0, 1000, True)
            for key in ('x', 'y', 'width', 'height'):
                number(p.get(key), key, 0 if key in ('x', 'y') else 1, 100)
            if p['x'] + p['width'] > 100 or p['y'] + p['height'] > 100:
                raise ValueError('The table rectangle must fit the 0–100 venue map.')
        elif kind == 'table_state':
            identifier(p.get('table_id'), 'Table ID'); identifier(p.get('review_id'), 'Source review ID')
            identifier(p.get('layout_record_id'), 'Layout record ID')
            number(p.get('layout_revision'), 'Layout revision', 1, 1000000, True)
            number(p.get('occupied_seats'), 'Occupied seats', 0, 1000, True)
            if type(p.get('in_use')) is not bool or start > now or end > now or known < end:
                raise ValueError('Use a completed observation interval and an explicit table-in-use value.')
            if p['occupied_seats'] and not p['in_use']:
                raise ValueError('An occupied seat requires table in use.')
        elif kind in ('stay', 'queue'):
            begin = moment(p.get('started_at' if kind == 'stay' else 'joined_at'), 'Start/join time')
            if begin > now:
                raise ValueError('Duration/queue observations cannot start in the future.')
            finishes = [p.get('ended_at')] if kind == 'stay' else [p.get('served_at'), p.get('left_at')]
            if sum(v is not None for v in finishes) > 1:
                raise ValueError('A queue party cannot be both served and abandoned.')
            actual_end = begin
            for value in finishes:
                if value is not None:
                    actual_end = moment(value, 'End/service time')
                    if not begin <= actual_end <= known:
                        raise ValueError('End/service must follow the start and precede knowledge time.')
            if start != begin or end < actual_end or known < begin:
                raise ValueError('Validity must start at the observed join/start and cover its observed end/service.')
            number(p.get('party_size'), 'Party size', 1, 10000, True)
            if kind == 'stay':
                identifier(p.get('table_id'), 'Table ID')
        elif kind == 'pos':
            if end > now or known < end or start % STEP or end - start != STEP:
                raise ValueError('POS summaries need a completed aligned half-hour.')
            for key in ('transactions', 'refund_transactions', 'items'):
                number(p.get(key), key, integer=True)
            for key in ('gross', 'refunds'):
                number(p.get(key), key, maximum=1e12)
            if p['refund_transactions'] > p['transactions']:
                raise ValueError('Refund transactions cannot exceed transactions in this net interval contract.')
            if p.get('currency') != 'ZAR':
                raise ValueError('This local POS view uses ZAR; do not join currencies.')
        elif kind == 'settings':
            for key, maximum in [('capacity', 100000), ('people_per_staff', 100000), ('busy_threshold', 100000),
                                 ('min_staff', 1000), ('max_staff', 1000), ('stale_minutes', 10080),
                                 ('bias_threshold', 100000), ('bias_windows', 1000)]:
                if p.get(key) is not None:
                    number(p[key], key, 0.01 if key == 'people_per_staff' else 0,
                           maximum, key in ('capacity', 'min_staff', 'max_staff', 'bias_windows'))
            if p.get('people_per_staff') == 0 or p.get('stale_minutes') == 0 or p.get('bias_windows') == 0:
                raise ValueError('Staff ratio, stale interval and bias window count must be positive.')
            if p.get('min_staff', 0) is not None and p.get('max_staff') is not None and p.get('min_staff', 0) > p['max_staff']:
                raise ValueError('Minimum staff cannot exceed maximum staff.')
            if p.get('pos_denominator') not in (None, 'arrivals'):
                raise ValueError('Conversion denominator, when selected, must be validated arrivals.')

    def import_records(self, entries, now=None, *, allow_automatic=False):
        now = time.time() if now is None else now
        if not isinstance(entries, list) or not 1 <= len(entries) <= 100:
            raise ValueError('Import 1–100 records per atomic batch.')
        if not allow_automatic and any(isinstance(e,dict) and isinstance(e.get('data'),dict)
                                     and e['data'].get('review_method')=='automatic' for e in entries):
            raise ValueError('Automatic decisions are created by the recorder policy, not imported as human reviews.')
        rows = [self._validate(e, now) for e in entries]
        result = []
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for row in rows:
                old = db.execute('SELECT * FROM records WHERE kind=? AND record_id=? ORDER BY revision DESC LIMIT 1',
                                 (row['kind'], row['record_id'])).fetchone()
                if (old and (row['revision'] != old['revision'] + 1 or row['known_at'] < old['known_at']
                             or any(row[k] != old[k] for k in ('room', 'source', 'regime', 'target')))
                        or not old and row['revision'] != 1):
                    raise ValueError('Revision conflict: refresh history and append the next revision with unchanged scope.')
                if row['kind'] == 'settings':
                    other = db.execute("SELECT record_id FROM records WHERE kind='settings' AND room=? AND source=? AND regime=? AND target=? AND record_id<>? LIMIT 1",
                                       (row['room'], row['source'], row['regime'], row['target'], row['record_id'])).fetchone()
                    if other:
                        raise ValueError('Revise the existing scenario/settings record for this scope.')
                if row['kind'] == 'table':
                    for existing in db.execute("SELECT record_id,data FROM records WHERE kind='table' AND room=? AND source=? AND regime=?", (row['room'], row['source'], row['regime'])):
                        if json.loads(existing['data'])['table_id'] == json.loads(row['data'])['table_id'] and existing['record_id'] != row['record_id']:
                            raise ValueError('Revise the existing layout identity for this table.')
                if row['kind'] == 'hours':
                    # One versioned record identity per local day; revisions reopen/alter it.
                    for existing in db.execute("SELECT record_id,data FROM records WHERE kind='hours' AND room=?", (row['room'],)):
                        if json.loads(existing['data'])['date'] == json.loads(row['data'])['date'] and existing['record_id'] != row['record_id']:
                            raise ValueError('Revise the existing exceptional-hours record for this date.')
                if row['kind'] == 'review' and self.collection:
                    for stream in json.loads(row['data']).get('stream_ids', []):
                        with self.collection.connect() as source_db:
                            found = source_db.execute('SELECT room,source FROM streams WHERE stream_id=?', (stream,)).fetchone()
                        if not found or found['room'] != row['room'] or found['source'] != row['source']:
                            raise ValueError('Reviewed stream must exist in this room and source.')
                sha = hashlib.sha256(encoded(row).encode()).hexdigest()
                columns = list(row) + ['sha256']
                db.execute(f'INSERT INTO records({",".join(columns)}) VALUES({",".join("?" for _ in columns)})',
                           [*row.values(), sha])
                result.append(dict(record_id=row['record_id'], revision=row['revision'], sha256=sha))
        return {'saved': result, 'recorded_at': stamp(now), 'source_acceptance_by_software': allow_automatic}

    def _review(self, records, source, regime, target, start, end, domain=None):
        matches = [r for r in records if r['kind'] == 'review' and r['source'] == source
                   and r['regime'] == regime and r['target'] == target
                   and r['valid_from'] <= start and r['valid_to'] >= end
                   and (domain or ('arrivals' if target == 'arrivals' else 'counts')) in r['data'].get('domains', ['counts'])]
        human=[r for r in matches if r['data'].get('review_method')!='automatic']
        if human:return human[0] if len(human)==1 and human[0]['data']['accepted'] else None
        # Adjacent automatic five-minute decisions can support a completed
        # half-hour, with their technical provenance retained.
        parts=[r for r in records if r['kind']=='review' and r['source']==source and r['regime']==regime
               and r['target']==target and r['data'].get('review_method')=='automatic'
               and r['valid_from']<end and r['valid_to']>start]
        if parts and all(r['data']['accepted'] for r in parts):
            cursor=start
            for r in sorted(parts,key=lambda r:r['valid_from']):
                if r['valid_from']>cursor:return None
                cursor=max(cursor,r['valid_to'])
            if cursor>=end:
                merged=dict(parts[0],valid_from=start,valid_to=end)
                merged['data']=dict(parts[0]['data'],stream_ids=sorted({s for r in parts for s in r['data']['stream_ids']}))
                return merged
        return matches[0] if len(matches)==1 and matches[0]['data']['accepted'] else None

    def open_at(self, at, records):
        local = datetime.fromtimestamp(at, ZA)
        day = local.date().isoformat()
        hours = [r for r in records if r['kind'] == 'hours' and r['data']['date'] == day]
        windows = hours[0]['data']['intervals'] if len(hours) == 1 else [[480, 1140]]
        minute = local.hour * 60 + local.minute
        return any(start <= minute < end for start, end in windows)

    def coverage(self, room, source, regime, target, start_day, days, as_of, include_imports=True):
        begin = midnight(start_day)
        finish = begin + days * 86400
        records = self.records(room, as_of)
        raw = []
        streams = []
        if self.collection and target != 'arrivals':
            with self.collection.connect() as db:
                streams = [dict(s) for s in db.execute('SELECT * FROM streams WHERE room=? AND source=? AND created_at<=?', (room, source, as_of))]
                raw = [dict(o) for o in db.execute('SELECT o.* FROM observations o JOIN streams s USING(stream_id) '
                    'WHERE s.room=? AND s.source=? AND o.observed_at>=? AND o.observed_at<? '
                    'AND o.ingested_at<=? ORDER BY o.slot', (room, source, begin, min(finish, as_of), as_of))]
        grouped = {}
        for row in raw:
            grouped.setdefault(row['slot'] // 360 * STEP, []).append(row)
        imported = {}
        if include_imports:
            label_kind = 'arrival' if target == 'arrivals' else 'occupancy_label'
            for row in records:
                if (row['kind'] == label_kind and row['source'] == source and row['regime'] == regime and row['target'] == target
                        and begin <= row['valid_from'] < finish):
                    imported.setdefault(row['valid_from'], []).append(row)
        bins = []
        scoped_reviews = [r for r in records if r['kind'] == 'review' and r['source'] == source
                          and r['regime'] == regime and r['target'] == target]
        for at in range(int(begin), int(finish), STEP):
            rows = grouped.get(at, [])
            rows = [adjudicate(r, scoped_reviews) for r in rows]
            usable = [r for r in rows if r['effective_quality_ok']]
            slots = [r['slot'] for r in usable]
            overlap = len(slots) != len(set(slots))
            stream_ids = sorted({r['stream_id'] for r in rows})
            review = self._review(records, source, regime, target, at, at + STEP)
            linked = bool(review and set(stream_ids) <= set(review['data'].get('stream_ids', [])))
            configs = {s['configuration_version'] for s in streams if s['stream_id'] in stream_ids}
            compatible = len(stream_ids) <= 1 or linked and len(configs) == 1
            seconds = len(set(slots)) * 5
            opened = self.open_at(at, records)
            complete = at + STEP <= as_of
            mean = math.fsum(r['count'] for r in usable) / len(usable) if usable and not overlap and compatible else None
            eligible = bool(opened and complete and seconds >= 1440 and linked and not overlap and compatible)
            if not opened:
                status = 'closed'
            elif not complete:
                status = 'future' if at > as_of else 'incomplete'
            elif overlap or not compatible:
                status = 'overlap'
            elif not rows:
                status = 'missing'
            elif seconds < 1440:
                status = 'partial' if seconds else 'invalid'
            else:
                status = 'reviewed' if linked else 'unreviewed'
            available = max([at + STEP] + [r['quality_available_at'] for r in rows]
                            + ([review['known_at'], review['recorded_at']] if linked else []))
            latest_observed = max((r['observed_at'] for r in usable), default=None)
            source_kind = 'recorded_stream' if rows else None
            provided = imported.get(at, [])
            if provided and opened and complete:
                row = provided[0]
                review = self._review(records, source, regime, target, at, at + STEP)
                approved = bool(review and review['record_id'] == row['data']['review_id'])
                if len(provided) > 1 or rows:
                    status, mean, eligible = 'overlap', None, False
                else:
                    source_kind = 'operator_imported_interval'
                    seconds = row['data']['covered_seconds']
                    mean = row['data'].get('count', row['data'].get('mean_people'))
                    eligible = bool(approved and seconds >= 1440)
                    status = 'imported_reviewed' if eligible else 'imported_partial' if seconds < 1440 else 'imported_unreviewed'
                    available = max(at + STEP, row['known_at'], row['recorded_at'])
                    latest_observed = at + STEP if seconds else None
            bins.append(dict(time=stamp(at), open=opened, status=status, source_kind=source_kind, covered_seconds=seconds,
                             observed_mean=mean if opened else None, label=mean if eligible else None,
                             stream_ids=stream_ids, latest_observed_at=stamp(latest_observed) if latest_observed is not None else None,
                             available_at=stamp(available)))
        return dict(bins=bins, streams=[dict(stream_id=s['stream_id'], session=s['session'], configuration=s['configuration_version']) for s in streams],
                    open_slots=sum(b['open'] for b in bins), reviewed_slots=sum(b['label'] is not None for b in bins),
                    covered_seconds=sum(b['covered_seconds'] for b in bins if b['open']),
                    schedule='Every day 08:00–19:00 SAST; versioned exceptional hours apply.',
                    recorded_reviewed_slots=sum(b['label'] is not None and b['source_kind'] == 'recorded_stream' for b in bins),
                    imported_reviewed_slots=sum(b['label'] is not None and b['source_kind'] == 'operator_imported_interval' for b in bins),
                    coverage_rule='Recorded streams: distinct valid five-second slots. Imported intervals: operator-declared coverage. Each needs ≥1,440 seconds and explicit source-quality review; these are different evidence sources.')

    def labels(self, room, source, regime, target, first, end, as_of):
        records = self.records(room, as_of)
        labels = {}
        if target != 'arrivals' and self.collection:
            begin_day = datetime.fromtimestamp(first, ZA).date()
            count = min(732, max(1, math.ceil((end - midnight(begin_day)) / 86400)))
            for point in self.coverage(room, source, regime, target, begin_day, count, as_of, include_imports=False)['bins']:
                at = timestamp(point['time'])
                if first <= at < end and point['label'] is not None:
                    labels[at] = dict(actual=point['label'], available_at=timestamp(point['available_at']), evidence='reviewed recorded stream')
        kind = 'arrival' if target == 'arrivals' else 'occupancy_label'
        grouped = {}
        for row in records:
            if (row['kind'] == kind and row['source'] == source and row['regime'] == regime and row['target'] == target
                    and first <= row['valid_from'] < end and row['valid_to'] <= as_of
                    and row['data']['covered_seconds'] >= 1440 and self.open_at(row['valid_from'], records)):
                review = self._review(records, source, regime, target, row['valid_from'], row['valid_to'])
                if review and review['record_id'] == row['data']['review_id']:
                    grouped.setdefault(row['valid_from'], []).append(row)
        for at, values in grouped.items():
            if len(values) != 1 or at in labels:
                labels.pop(at, None)  # duplicate independent labels require explicit correction, not averaging
            else:
                row = values[0]
                labels[at] = dict(actual=row['data'].get('count', row['data'].get('mean_people')),
                                  available_at=max(row['recorded_at'], row['known_at'], row['valid_to']), evidence=row['data']['evidence'])
        return labels

    def issue(self, payload, now=None, *, sarimax_root=None):
        now = time.time() if now is None else now
        room, source, regime, target = self.scope(payload.get('room', 'room-1'), payload.get('source', 'ai'),
                                                payload.get('regime', 'unreviewed'), payload.get('target', 'camera_visible_people'))
        day = local_day(payload.get('start'))
        begin = midnight(day)
        mode = payload.get('mode', 'baseline')
        if mode == 'history_sarimax':
            if (sarimax_root is None or source != 'sensor' or target != 'people_present'
                    or day != datetime.fromtimestamp(now, ZA).date()):
                raise ValueError('The built-in SARIMAX outlook starts today and uses doorway occupancy.')
        elif begin <= now or begin > now + 8 * 86400:
            raise ValueError('Issue a future seven-day plan starting within the next eight days.')
        records = self.records(room, now)
        history = self.labels(room, source, regime, target, now - 56 * 86400, now, now)
        issue_group = uuid.uuid4().hex
        specifications = []
        if mode == 'baseline':
            if not history:
                raise ValueError('No completed, independently reviewed target labels are available for a baseline.')
            for model, lag in [('last_value', 0), ('daily_seasonal', 86400), ('weekly_seasonal', 7 * 86400)]:
                points = []
                for at in range(int(begin), int(begin + 7 * 86400), STEP):
                    value = None
                    if self.open_at(at, records):
                        observed = history.get(at - lag) if lag else history.get(max(history))
                        if observed and observed['available_at'] <= now and (lag or now - max(history) <= 3600):
                            value = observed['actual']
                    points.append(dict(time=stamp(at), point=value))
                if any(p['point'] is not None for p in points):
                    specifications.append(dict(model=model, points=points, provenance='Transparent historical baseline; no fitting.',
                                               intervals_calibrated=False, artifact_sha256=None))
        elif mode == 'history_sarimax':
            from .history_sarimax import MODEL_FOLDER, report

            forecast = report(sarimax_root, room=room, anchor=True, days=7, now=now)
            by_start = {p['interval_start']: p for p in forecast['points']}
            points = []
            for at in range(int(begin), int(begin + 7 * 86400), STEP):
                slot = dict(time=stamp(at), point=None)
                predicted = by_start.get(slot['time'])
                if at > now and predicted and predicted['count'] is not None and self.open_at(at, records):
                    slot['point'] = predicted['count']
                    slot.update({key: predicted[key] for key in ('lower80', 'upper80', 'lower95', 'upper95')})
                points.append(slot)
            if any(slot['point'] is not None for slot in points):
                model_path = Path(sarimax_root) / MODEL_FOLDER / 'model.json'
                specifications.append(dict(model='SARIMAX (recorded + estimated history)', points=points,
                                           generated_at=forecast['issued_at'], provenance=forecast['message'],
                                           sensor_anchor=forecast['sensor_anchor'],
                                           artifact_sha256=hashlib.sha256(model_path.read_bytes()).hexdigest(),
                                           intervals_calibrated=False))
        elif mode == 'fixed_import':
            artifact = payload.get('artifact')
            if not isinstance(artifact, dict) or set(artifact) - {'model', 'generated_at', 'sha256', 'operator_review', 'points'}:
                raise ValueError('Import the documented fixed forecast envelope.')
            text(artifact.get('model'), 'Fixed model', 100)
            if artifact['model'] in ('last_value', 'daily_seasonal', 'weekly_seasonal'):
                raise ValueError('Fixed model names must not impersonate reserved historical baselines.')
            generated = moment(artifact.get('generated_at'), 'Artifact generation time')
            if generated > now or generated < now - 86400:
                raise ValueError('Use a fixed forecast generated within the last day and available now; historical backdating is disabled.')
            if not isinstance(artifact.get('sha256'), str) or not re.fullmatch('[a-f0-9]{64}', artifact['sha256']):
                raise ValueError('Supply the fixed parameter artifact SHA256.')
            text(artifact.get('operator_review'), 'Operator artifact review')
            if not self._review(records, source, regime, target, begin, begin + 7 * 86400):
                raise ValueError('The full forecast scope needs an explicit operator source-quality review.')
            points = artifact.get('points')
            if not isinstance(points, list) or len(points) != 336:
                raise ValueError('A seven-day import must contain every one of the 336 half-hour slots.')
            normalized = []
            for index, point in enumerate(points):
                if not isinstance(point, dict) or set(point) - {'time', 'point', 'lower80', 'upper80', 'lower95', 'upper95'}:
                    raise ValueError('Invalid forecast point fields.')
                at = moment(point.get('time'), 'Forecast slot')
                if at != begin + index * STEP:
                    raise ValueError('Forecast slots must be ordered, aligned and contiguous.')
                value = point.get('point')
                opened = self.open_at(at, records)
                bands = [point.get(key) for key in ('lower95', 'lower80', 'upper80', 'upper95')]
                if not opened:
                    if value is not None or any(v is not None for v in bands):
                        raise ValueError('Closed slots must have null points and intervals.')
                elif value is not None:
                    number(value, 'Prediction')
                    if any(v is not None for v in bands):
                        for value_band in bands:
                            number(value_band, 'Prediction bound')
                        if not bands[0] <= bands[1] <= value <= bands[2] <= bands[3]:
                            raise ValueError('Bounds must satisfy lower95 ≤ lower80 ≤ point ≤ upper80 ≤ upper95.')
                elif any(v is not None for v in bands):
                    raise ValueError('Missing predictions cannot carry uncertainty bounds.')
                normalized.append({**point, 'time': stamp(at), 'point': value})
            specifications = [dict(model=artifact['model'], points=normalized, provenance=artifact['operator_review'],
                                   generated_at=stamp(generated), artifact_sha256=artifact['sha256'], intervals_calibrated=False)]
            # Archive genuinely contemporaneous matched baselines alongside the candidate.
            for model, lag in [('daily_seasonal', 86400), ('weekly_seasonal', 7 * 86400)]:
                points_baseline = []
                for point in normalized:
                    at = timestamp(point['time'])
                    old = history.get(at - lag)
                    points_baseline.append(dict(time=point['time'], point=old['actual'] if old and self.open_at(at, records) else None))
                if any(p['point'] is not None for p in points_baseline):
                    specifications.append(dict(model=model, points=points_baseline, provenance='Matched issue-time historical baseline.',
                                               intervals_calibrated=False, artifact_sha256=None))
        else:
            raise ValueError('Choose baseline, history_sarimax or fixed_import.')
        if not specifications:
            raise ValueError('No eligible issue-time history supports these future slots.')
        # Seasonal scaling is fixed from training labels genuinely available at issue time.
        diffs = [abs(v['actual'] - history[t - 7 * 86400]['actual']) for t, v in history.items() if t - 7 * 86400 in history]
        scale = math.fsum(diffs) / len(diffs) if diffs else None
        ids = []
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            for spec in specifications:
                fid = uuid.uuid4().hex
                spec.update(scale=scale, scale_n=len(diffs), knowledge_cutoff=stamp(now),
                            input_record_hashes=[r['sha256'] for r in records], model_acceptance=False,
                            schedule_version='za-daily-0800-1900-20261027-v1')
                body = encoded(spec)
                db.execute('INSERT INTO forecasts VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                           (fid, issue_group, room, source, regime, target, now, begin, spec['model'], body,
                            hashlib.sha256(body.encode()).hexdigest()))
                ids.append(fid)
        return dict(forecast_ids=ids, issued_at=stamp(now), issue_group=issue_group, fitted=False,
                    message='Issued predictions archived. Accuracy and interval calibration await later eligible labels.')

    def forecast_rows(self, room, source, regime, target, as_of):
        with self.connect() as db:
            rows = db.execute('SELECT * FROM forecasts WHERE room=? AND source=? AND regime=? AND target=? '
                              'AND issued_at<=? ORDER BY issued_at,forecast_id', (room, source, regime, target, as_of)).fetchall()
        return [dict(r, data=json.loads(r['data'])) for r in rows]

    def scorecard(self, room, source, regime, target, now):
        forecasts = self.forecast_rows(room, source, regime, target, now)
        if not forecasts:
            return dict(models=[], comparisons=[], note='Issue forecasts before outcomes occur. No retrospective predictions are accepted.')
        first = min(r['start'] for r in forecasts)
        labels = self.labels(room, source, regime, target, first, now, now)
        model_rows, groups = {}, {}
        # Repeated plans remain separate issue origins; no cherry-picked latest prediction per outcome.
        for forecast in forecasts:
            matched = []
            for p in forecast['data']['points']:
                at = timestamp(p['time'])
                label = labels.get(at)
                if p.get('point') is not None and label and at > forecast['issued_at'] and label['available_at'] > forecast['issued_at']:
                    lead_day = (datetime.fromtimestamp(at, ZA).date()
                                - datetime.fromtimestamp(forecast['issued_at'], ZA).date()).days
                    matched.append(dict(p, actual=label['actual'], lead_day=lead_day))
            identity = forecast['model'] + (' @' + forecast['data']['artifact_sha256'] if forecast['data'].get('artifact_sha256') else '')
            issue_inputs = self.records(room, forecast['issued_at'])
            for point in matched:
                at = timestamp(point['time'])
                point['event_cohort'] = 'announced_event' if any(r['kind'] == 'event' and r['valid_from'] <= at < r['valid_to'] for r in issue_inputs) else 'ordinary'
            model_rows.setdefault(identity, []).append((forecast, matched))
            groups.setdefault(forecast['issue_group'], {})[forecast['model']] = (forecast, matched)
        models = []
        for model, batches in model_rows.items():
            rows = [p for _, points in batches for p in points]
            # MASE must retain each origin's training scale; zero/absent scale yields null.
            scaled = [abs(p['point'] - p['actual']) / f['data']['scale'] for f, points in batches
                      if f['data']['scale'] and f['data']['scale'] > 0 for p in points]
            stats = metric(rows)
            stats['mase'] = math.fsum(scaled) / len(scaled) if scaled and len(scaled) == len(rows) else None
            models.append(dict(model=model, artifact_sha256=batches[0][0]['data'].get('artifact_sha256'), issued_plans=len(batches), **stats,
                               by_lead_day=[dict(day=d, **metric([p for p in rows if p['lead_day'] == d]))
                                            for d in sorted(set(range(1, 8)) | {p['lead_day'] for p in rows})],
                               by_event=[dict(cohort=c, **metric([p for p in rows if p['event_cohort'] == c])) for c in ('announced_event', 'ordinary')]))
        comparisons = []
        for group, variants in groups.items():
            for model, (candidate_forecast, points) in variants.items():
                if model in ('weekly_seasonal', 'daily_seasonal', 'last_value'):
                    continue
                for baseline in ('weekly_seasonal', 'daily_seasonal'):
                    if baseline not in variants:
                        continue
                    baseline_points = {p['time']: p for p in variants[baseline][1]}
                    candidate = [p for p in points if p['time'] in baseline_points]
                    matched_baseline = [baseline_points[p['time']] for p in candidate]
                    cm, bm = metric(candidate), metric(matched_baseline)
                    comparisons.append(dict(issue_group=group, model=model + (' @' + candidate_forecast['data']['artifact_sha256'] if candidate_forecast['data'].get('artifact_sha256') else ''), baseline=baseline, n=len(candidate),
                        mae=cm['mae'], baseline_mae=bm['mae'], improvement=bm['mae'] - cm['mae'] if candidate else None))
        return dict(models=models, comparisons=comparisons,
                    note='Only immutable forecasts issued before completed, reviewed labels. Comparisons use identical issue group/target/slots. Lead days count SAST calendar dates from issuance; later-start plans retain their later lead days. Small cohorts do not establish accuracy.')

    def operational(self, records, room, source, regime, target, now, points):
        settings = [r for r in records if r['kind'] == 'settings' and r['valid_from'] <= now < r['valid_to']]
        options = settings[-1]['data'] if len(settings) == 1 else {}
        capacity, ratio = options.get('capacity'), options.get('people_per_staff')
        threshold = options.get('busy_threshold')
        scenarios = []
        for point in points:
            value = point.get('point')
            if value is None:
                continue
            is_presence = target != 'arrivals'
            staff = max(options.get('min_staff') or 0, math.ceil(value / ratio)) if ratio else None
            max_staff = options.get('max_staff')
            scenarios.append(dict(time=point['time'], predicted=value,
                utilisation_percent=value / capacity * 100 if is_presence and capacity and capacity > 0 else None,
                over_capacity=bool(is_presence and capacity is not None and value > capacity),
                suggested_staff=staff, staffing_gap=max(0, staff - max_staff) if staff is not None and max_staff is not None else None,
                upper95_staff=max(options.get('min_staff') or 0, math.ceil(point['upper95'] / ratio)) if ratio and point.get('upper95') is not None else None,
                busy=value >= threshold if threshold is not None else None))
        bookings = [r for r in records if r['kind'] == 'reservation']
        reservation_bins = {}
        for row in bookings:
            at = row['valid_from'] // STEP * STEP
            bucket = reservation_bins.setdefault(stamp(at), dict(booked=0, cancelled=0, seated=0, no_show=0, walk_in=0))
            bucket[row['data']['status']] += row['data']['party_size']
        weather_candidates = [r for r in records if r['kind'] == 'weather' and r['valid_to'] > now]
        weather_groups = {}
        weather_conflicts = []
        for row in weather_candidates:
            key = (row['data']['location'], row['data']['provider'], row['valid_from'], row['valid_to'])
            weather_groups.setdefault(key, []).append(row)
        weather = []
        for key, candidates in weather_groups.items():
            newest = max(timestamp(r['data']['forecast_issued_at']) for r in candidates)
            latest_weather = [r for r in candidates if timestamp(r['data']['forecast_issued_at']) == newest]
            if len({encoded(r['data']) for r in latest_weather}) > 1:
                weather_conflicts.append(dict(location=key[0], provider=key[1], valid_from=stamp(key[2])))
            else:
                weather.append(latest_weather[-1])
        weather.sort(key=lambda r: (r['valid_from'], r['data']['provider'], r['data']['location']))
        tables = [r for r in records if r['kind'] == 'table' and r['valid_from'] <= now < r['valid_to']]
        table_views = []
        for table in tables:
            td = table['data']
            states = [r for r in records if r['kind'] == 'table_state' and r['data']['table_id'] == td['table_id'] and r['valid_to'] <= now
                      and r['valid_from'] >= table['valid_from'] and r['valid_to'] <= table['valid_to']
                      and r['data']['layout_record_id'] == table['record_id'] and r['data']['layout_revision'] == table['revision']
                      and r['source'] == table['source'] and r['regime'] == table['regime']]
            eligible = [r for r in states if self._review(records, r['source'], r['regime'], r['target'], r['valid_from'], r['valid_to'], 'table_seats')
                        and self._review(records, r['source'], r['regime'], r['target'], r['valid_from'], r['valid_to'], 'table_seats')['record_id'] == r['data']['review_id']
                        and r['data']['occupied_seats'] <= td['seats']]
            latest = max(eligible, key=lambda r: r['valid_to'], default=None)
            current_overlap = bool(latest and any(
                r['id'] != latest['id'] and r['valid_from'] < latest['valid_to']
                and latest['valid_from'] < r['valid_to'] for r in eligible))
            if current_overlap:
                latest = None
            if latest and (now - latest['valid_to'] > 300 or latest['data']['occupied_seats'] > td['seats']):
                latest = None
            overlap = any(a['valid_from'] < b['valid_to'] and b['valid_from'] < a['valid_to'] for i, a in enumerate(eligible) for b in eligible[i + 1:])
            seat_seconds = math.fsum(r['data']['occupied_seats'] * (r['valid_to'] - r['valid_from']) for r in eligible) if not overlap else None
            observed_seconds = math.fsum(r['valid_to'] - r['valid_from'] for r in eligible) if not overlap else 0
            table_views.append(dict(**td, occupied_seats=latest['data']['occupied_seats'] if latest else None,
                in_use=latest['data']['in_use'] if latest else None, observed_seconds=observed_seconds,
                seat_utilisation_percent=seat_seconds / (observed_seconds * td['seats']) * 100 if observed_seconds and td['seats'] else None,
                overlap=overlap, current_overlap=current_overlap))
        durations = []
        active_stays = []
        for r in records:
            if r['kind'] != 'stay':
                continue
            p = r['data']; begin = timestamp(p['started_at']); end = p.get('ended_at')
            if end:
                durations.append((timestamp(end) - begin) / 60)
            else:
                active_stays.append(dict(table_id=p['table_id'], elapsed_minutes=(now - begin) / 60))
        durations.sort()
        def quantile(values, q):
            if not values:
                return None
            index = (len(values) - 1) * q; low = math.floor(index); high = math.ceil(index)
            return values[low] * (high - index) + values[high] * (index - low) if high != low else values[low]
        med = quantile(durations, .5)
        for stay in active_stays:
            survivors = [d for d in durations if d >= stay['elapsed_minutes']]
            stay.update(remaining_median_minutes=None, historical_survivors=len(survivors))
        queue_rows = [r['data'] for r in records if r['kind'] == 'queue']
        waits = sorted((timestamp(r['served_at']) - timestamp(r['joined_at'])) / 60 for r in queue_rows if r.get('served_at'))
        abandoned = sum(bool(r.get('left_at')) for r in queue_rows)
        waiting = [dict(elapsed_minutes=(now - timestamp(r['joined_at'])) / 60, party_size=r['party_size']) for r in queue_rows if not r.get('served_at') and not r.get('left_at')]
        pos_rows = [r for r in records if r['kind'] == 'pos']
        pos_buckets = {}
        for row in pos_rows:
            pos_buckets.setdefault(row['valid_from'], []).append(row)
        arrival_labels = self.labels(room, source, regime, 'arrivals', now - 56 * 86400, now, now) if options.get('pos_denominator') == 'arrivals' else {}
        pos_intervals = []
        for at, rows in sorted(pos_buckets.items()):
            if len(rows) != 1:
                pos_intervals.append(dict(time=stamp(at), status='duplicate', net_sales=None, conversion=None)); continue
            p = rows[0]['data']; net = p['transactions'] - p['refund_transactions']; denominator = arrival_labels.get(at, {}).get('actual')
            pos_intervals.append(dict(time=stamp(at), status='observed', net_sales=p['gross'] - p['refunds'], net_transactions=net,
                items=p['items'], arrivals=denominator, conversion=net / denominator if denominator and denominator > 0 else None))
        return dict(settings=options, scenarios=scenarios,
            scenario_note='Operator assumptions; predicted demand is never clipped to capacity. Upper bounds are conditional, uncalibrated ranges; staffing is advisory.',
            reservations=[dict(time=k, **v) for k, v in sorted(reservation_bins.items())],
            reservation_note='Latest snapshot available by the selected as-of time; expected party sizes are separate from occupancy.',
            weather_conflicts=weather_conflicts, weather=[dict(valid_from=stamp(r['valid_from']), valid_to=stamp(r['valid_to']), received_at=stamp(r['recorded_at']), **r['data']) for r in weather],
            tables=table_views, dwell=dict(completed_n=len(durations), censored_n=len(active_stays), completed_median_minutes=med,
                completed_p10_minutes=quantile(durations, .1), completed_p90_minutes=quantile(durations, .9), active=active_stays,
                note='Completed-stay descriptive statistics; unfinished stays are right-censored. No validated release-time forecast.'),
            queue=dict(served_n=len(waits), abandoned_n=abandoned, waiting=waiting,
                served_median_wait_minutes=quantile(waits, .5), served_p90_wait_minutes=quantile(waits, .9),
                predicted_wait_minutes=None, note='Observed served waits exclude abandoned and unfinished waits; forecast waits need validated queue/service models.'),
            pos=dict(intervals=pos_intervals, net_sales=math.fsum(r['net_sales'] for r in pos_intervals if r['net_sales'] is not None) if pos_intervals else None,
                     note='ZAR interval summaries. Conversion needs matched reviewed arrivals with a positive denominator; occupancy is never used as visitors.'))

    def report(self, room='room-1', source='ai', regime='unreviewed', target='camera_visible_people', start=None,
               coverage_start=None, as_of=None, now=None):
        now = time.time() if now is None else now
        as_of = now if as_of is None else moment(as_of, 'As-of time')
        if as_of > now:
            raise ValueError('As-of knowledge cannot be in the future.')
        self.scope(room, source, regime, target)
        today = datetime.fromtimestamp(as_of, ZA).date()
        day = local_day(start) if start else today + timedelta(days=1)
        cover_day = local_day(coverage_start) if coverage_start else today - timedelta(days=6)
        if abs((day - today).days) > 366 or abs((cover_day - today).days) > 366:
            raise ValueError('Select a planning or coverage week within one year of the as-of date.')
        records = self.records(room, as_of)
        coverage = self.coverage(room, source, regime, target, cover_day, 7, as_of)
        forecasts = [r for r in self.forecast_rows(room, source, regime, target, as_of) if r['start'] == midnight(day)]
        latest = max(forecasts, key=lambda r: (r['issued_at'], r['model'] not in ('last_value', 'daily_seasonal', 'weekly_seasonal'), r['model'] == 'weekly_seasonal'), default=None)
        issued_points = {p['time']: p for p in latest['data']['points']} if latest else {}
        points, annotations = [], []
        issue_records = self.records(room, latest['issued_at']) if latest else []
        calendar = self.calendar()
        for index in range(336):
            at = midnight(day) + index * STEP
            opened = self.open_at(at, records)
            point = issued_points.get(stamp(at), dict(time=stamp(at), point=None))
            # Preserve original issued schedule alongside today's revised operating status.
            changed = bool(latest and opened != self.open_at(at, issue_records))
            shown = dict(point)
            if not opened:
                shown.update(point=None, lower80=None, upper80=None, lower95=None, upper95=None)
            points.append(dict(shown, open=opened, archived_point=point.get('point') if changed else None, current_schedule_changed=changed))
        for offset in range(7):
            at = datetime.fromtimestamp(midnight(day + timedelta(days=offset)), timezone.utc)
            annotation = dict(local_date=(day + timedelta(days=offset)).isoformat(), holidays=[], paydays=[], calendar_available=False)
            if calendar:
                try:
                    annotation.update(calendar.annotations(at, datetime.fromtimestamp(as_of, timezone.utc)), calendar_available=True,
                                      calendar_version=calendar.data['version'])
                except ValueError:
                    pass
            annotation['events'] = [r['data']['title'] for r in records if r['kind'] == 'event' and r['valid_from'] < at.timestamp() + 86400 and r['valid_to'] > at.timestamp()]
            annotations.append(annotation)
        scorecard = self.scorecard(room, source, regime, target, as_of)
        scoped = [r for r in records if (r['source'] == source and r['regime'] == regime and r['target'] == target)
                  or r['kind'] in ('hours', 'event', 'reservation', 'weather')]
        # POS and table/duration inputs share the declared source/regime, never another layout or source.
        operations = self.operational(scoped, room, source, regime, target, as_of, points)
        alerts = []
        if not any(b['covered_seconds'] for b in coverage['bins']):
            alerts.append(dict(code='NO_RECENT_DATA', message='No valid observations in the coverage week.'))
        if any(b['status'] == 'overlap' for b in coverage['bins']):
            alerts.append(dict(code='OVERLAPPING_SESSIONS', message='Overlapping/incompatible sessions need explicit review.'))
        if not coverage['reviewed_slots']:
            alerts.append(dict(code='SOURCE_REVIEW_REQUIRED', message='No complete reviewed half-hours in the coverage week.'))
        if len({s['configuration'] for s in coverage['streams']}) > 1:
            alerts.append(dict(code='SOURCE_CONFIGURATION_CHANGED', message='Multiple camera/source configurations remain separate; review compatibility.'))
        latest_valid = [timestamp(b['latest_observed_at']) for b in coverage['bins'] if b['latest_observed_at']]
        stale_minutes = operations['settings'].get('stale_minutes') or 60
        if latest_valid and as_of - max(latest_valid) > stale_minutes * 60:
            alerts.append(dict(code='STALE_SOURCE', message=f'Latest valid source interval is older than the {stale_minutes:g}-minute review threshold.'))
        if operations['weather_conflicts']:
            alerts.append(dict(code='WEATHER_SNAPSHOT_CONFLICT', message='Conflicting weather snapshots share provider, location, validity and issue time; input is withheld.'))
        if any(t['overlap'] for t in operations['tables']):
            alerts.append(dict(code='TABLE_OBSERVATION_OVERLAP', message='Overlapping table observations cannot establish time-weighted utilisation.'))
        threshold = operations['settings'].get('bias_threshold')
        residual_n = operations['settings'].get('bias_windows')
        if latest and threshold is not None and residual_n:
            outcomes = self.labels(room, source, regime, target, as_of - 28 * 86400, as_of, as_of)
            residuals = {}
            for forecast in self.forecast_rows(room, source, regime, target, as_of):
                if (forecast['model'] != latest['model'] or forecast['data'].get('artifact_sha256') != latest['data'].get('artifact_sha256')):
                    continue
                for point in forecast['data']['points']:
                    at = timestamp(point['time'])
                    label = outcomes.get(at)
                    if point.get('point') is not None and label and at > forecast['issued_at'] and label['available_at'] > forecast['issued_at']:
                        previous = residuals.get(at)
                        if previous is None or forecast['issued_at'] > previous[0]:
                            residuals[at] = (forecast['issued_at'], point['point'] - label['actual'])
            tail = sorted(residuals)[-residual_n:]
            if len(tail) == residual_n and all(tail[i] - tail[i-1] == STEP for i in range(1, len(tail))):
                bias = math.fsum(residuals[t][1] for t in tail) / residual_n
                if abs(bias) >= threshold:
                    alerts.append(dict(code='SUSTAINED_FORECAST_BIAS', message=f'The last {residual_n} matched consecutive half-hours have mean signed error {bias:.2f}; review this model/source.'))
        if not latest:
            alerts.append(dict(code='NO_ISSUED_FORECAST', message='No issued forecast for the selected week. Eligible history or a reviewed fixed export is required.'))
        elif latest['issued_at'] < as_of - 86400:
            alerts.append(dict(code='STALE_FORECAST', message='Selected forecast was issued over one day ago.'))
        if any(p['current_schedule_changed'] for p in points):
            alerts.append(dict(code='HOURS_CHANGED_AFTER_ISSUE', message='Opening hours changed after issuance; archived predictions retain their original schedule.'))
        audit = [r for r in scoped if r['kind'] == 'audit']
        audit_pairs = [dict(point=r['data']['measured_count'], actual=r['data']['manual_count']) for r in audit if r['data'].get('measured_count') is not None]
        return dict(synthetic_preview=(self.root / 'SYNTHETIC_PREVIEW').exists(), generated_at=stamp(now), as_of=stamp(as_of), room=room, source=source, regime=regime, target=target,
            coverage=coverage, planner=dict(start=day.isoformat(), points=points, annotations=annotations,
                status='issued' if latest else 'unavailable', model=latest['model'] if latest else None,
                forecast_id=latest['forecast_id'] if latest else None, issued_at=stamp(latest['issued_at']) if latest else None,
                prediction_count=sum(p['point'] is not None for p in points), open_slots=sum(p['open'] for p in points),
                intervals_calibrated=False, fitted_by_this_service=False,
                note='Half-hour concurrent counts and arrivals remain separate targets; missing/closed slots are null. Pointwise bounds cannot be added into daily uncertainty.'),
            scorecard=scorecard, operations=operations, alerts=alerts, count_audit=metric(audit_pairs),
            records=[dict(r, known_at=stamp(r['known_at']), recorded_at=stamp(r['recorded_at']), valid_from=stamp(r['valid_from']), valid_to=stamp(r['valid_to'])) for r in records],
            history=self.history(room, as_of), contract_version='venue-planning-v1',
            source_acceptance_by_software=any(r['kind']=='review' and r['data'].get('review_method')=='automatic' and r['data']['accepted'] for r in records))

    def history(self, room, as_of):
        with self.connect() as db:
            rows = db.execute('SELECT kind,record_id,revision,known_at,recorded_at,active,sha256 FROM records '
                              'WHERE room=? AND recorded_at<=? ORDER BY id DESC LIMIT 200', (room, as_of)).fetchall()
        return [dict(r, known_at=stamp(r['known_at']), recorded_at=stamp(r['recorded_at'])) for r in rows]
