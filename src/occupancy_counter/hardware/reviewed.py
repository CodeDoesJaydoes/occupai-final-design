"""Operator-recorded crossings, separate from immutable sensor events."""
from datetime import date, datetime, timedelta, timezone
import json
import uuid

from .store import APIError, COUNT_RESET_TIMEZONE, integer, text_field


def confirm_crossing(store, data):
    if set(data) != {'room_id','issue_id','direction','reviewed_by','note','evidence_time','expected_count'}:
        raise APIError('Use the reviewed-crossing fields.')
    room_id = text_field(data, 'room_id')
    issue_id = text_field(data, 'issue_id')
    if issue_id.startswith('manual-'):
        raise APIError('Use a saved review flag.')
    reviewer = text_field(data, 'reviewed_by', 100)
    note = data.get('note')
    if not isinstance(note, str) or len(note) > 1000:
        raise APIError('Review comment must be at most 1000 characters.')
    expected = integer(data, 'expected_count')
    try:
        evidence = datetime.fromisoformat(data['evidence_time'].replace('Z','+00:00'))
        if evidence.utcoffset() is None: raise ValueError()
    except (KeyError, TypeError, ValueError, AttributeError):
        raise APIError('A dated review flag is required.') from None
    return _record_crossing(store, room_id, issue_id, reviewer, data.get('direction'), note,
                            evidence=evidence, expected=expected, evidence_time=data['evidence_time'])


def add_manual_crossing(store, data):
    if set(data) != {'room_id', 'request_id', 'direction', 'reviewed_by', 'counting_day'}:
        raise APIError('Use the manual crossing fields.')
    room_id = text_field(data, 'room_id')
    reviewer = text_field(data, 'reviewed_by', 100)
    try:
        request_id = uuid.UUID(data['request_id'])
        counting_day = date.fromisoformat(data['counting_day'])
    except (TypeError, ValueError, AttributeError):
        raise APIError('A crossing request ID and counting date are required.') from None
    return _record_crossing(store, room_id, f'manual-{request_id}', reviewer, data.get('direction'),
                            'Manual crossing from Live overview.', counting_day=counting_day)


def _record_crossing(store, room_id, issue_id, reviewer, direction, note, *,
                     evidence=None, expected=None, evidence_time=None, counting_day=None):
    if direction not in ('ENTER', 'EXIT'):
        raise APIError('Choose Entry or Exit.')
    manual = counting_day is not None
    from . import store as ledger
    stamp = lambda at: at.astimezone(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00','Z')
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        now = ledger.datetime.now(timezone.utc)
        midnight = now.astimezone(COUNT_RESET_TIMEZONE).replace(hour=0,minute=0,second=0,microsecond=0)
        old = db.execute('SELECT * FROM reviewed_crossings WHERE room_id=? AND issue_id=?',(room_id,issue_id)).fetchone()
        if old:
            if old['direction'] != direction:
                message = ('This request already has a crossing in the other direction.' if manual
                           else 'This flag already has a confirmed crossing. Check review history.')
                raise APIError(message, 409)
            return dict(ok=True, duplicate=True, correction=dict(old))
        if manual and midnight.date() != counting_day:
            raise APIError('The counting day changed. Check the current room totals and try again.', 409)
        room = db.execute('SELECT * FROM rooms WHERE room_id=?',(room_id,)).fetchone()
        if not room: raise APIError('Unknown room.',404)
        state = store.room_state(db,room,day_start=stamp(midnight),day_end=stamp(midnight+timedelta(days=1)))
        if not manual:
            if state['count'] != expected:
                raise APIError('The room count changed. Reload the review before confirming.',409)
            baseline = state['last_reconciliation']
            if not midnight <= evidence <= now or (baseline and evidence <= datetime.fromisoformat(baseline['created_at'].replace('Z','+00:00'))):
                raise APIError('This flag predates the current count baseline. Verify the current headcount instead.',409)
            for health in db.execute('SELECT h.diagnostics FROM device_health h JOIN devices n USING(node_id) JOIN doors d USING(door_id) WHERE d.room_id=?',(room_id,)):
                diagnostics = json.loads(health[0])
                if diagnostics.get('queued_events',0) or diagnostics.get('trace_recording'):
                    raise APIError('Stop recording and wait for buffered events before confirming a missed crossing.',409)
            if store.room_has_sequence_gap(db, room_id):
                raise APIError('Resolve missing event sequences before confirming a missed crossing.',409)
        delta = 1 if direction == 'ENTER' else -1
        count = state['count'] + delta
        if not 0 <= count <= room['capacity']:
            if manual:
                raise APIError('The room is already at capacity.' if delta > 0 else 'The room count is already zero.', 409)
            raise APIError('This correction would exceed the room count limits. Verify the headcount instead.',409)
        watermark = db.execute('SELECT COALESCE(MAX(rowid),0) FROM door_events').fetchone()[0]
        cursor = db.execute('INSERT INTO reviewed_crossings(room_id,issue_id,direction,delta,reviewed_by,note,evidence_time,created_at,event_watermark,previous_count,new_count) VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                            (room_id,issue_id,direction,delta,reviewer,note,evidence_time or stamp(now),stamp(now),watermark,state['count'],count))
        saved = dict(db.execute('SELECT * FROM reviewed_crossings WHERE id=?',(cursor.lastrowid,)).fetchone())
    return dict(ok=True,duplicate=False,correction=saved)
