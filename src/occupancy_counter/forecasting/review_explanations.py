"""Conservative explanations from recorded balances, flags and crossing events."""
import math


def recommendation(measured=None, actual=None, flags=(), events=()):
    paired = all(type(v) in (int, float) and math.isfinite(v) and v >= 0 for v in (measured, actual))
    if paired:
        difference = measured - actual
        if difference < 0:
            title = 'Possible missed entry'
            detail = f'The recorded count is {abs(difference):g} below the observed count. A missed ENTER or an extra EXIT could produce this difference.'
        elif difference > 0:
            title = 'Possible missed exit'
            detail = f'The recorded count is {difference:g} above the observed count. A missed EXIT or an extra ENTER could produce this difference.'
        else:
            title = 'Counts match'
            detail = 'The recorded and observed counts agree at this time. This check alone does not explain earlier warnings.'
        basis = 'manual_count_difference'
    elif measured == 0 and 'COUNT_OUT_OF_BOUNDS' in flags:
        title = 'Possible missed entry'
        detail = 'A zero count with an out-of-bounds warning is consistent with more EXITs than the starting count and ENTERs allow. A missed ENTER, an extra EXIT or an incorrect starting count could explain it.'
        basis = 'lower_count_bound'
    elif any(f.startswith(('POSSIBLE_MISSED_CROSSINGS:', 'SENSOR_QUALITY:', 'LOST_EVENTS:', 'NODE_OFFLINE:', 'NODE_FAULT:')) for f in flags):
        title = 'Possible missed crossing'
        detail = 'Sensor coverage or event delivery was interrupted. These records do not establish whether an entry or exit was missed.'
        basis = 'sensor_warning'
    else:
        title = 'Direction undetermined'
        detail = 'The available readings do not establish a missed entry or exit. Compare the recorded count with what you observed at this time.'
        basis = 'insufficient_evidence'
    entries = sum(e.get('direction') == 'ENTER' for e in events)
    exits = sum(e.get('direction') == 'EXIT' for e in events)
    if events:
        detail += f' Nearby recorded crossings: {entries} ENTER, {exits} EXIT. These are ledger events, not independent confirmation of movement.'
    return dict(title=title, detail=detail, basis=basis, recorded_entries=entries, recorded_exits=exits)
