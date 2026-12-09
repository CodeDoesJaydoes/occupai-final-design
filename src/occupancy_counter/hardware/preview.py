"""Ephemeral Wi-Fi preview. No frame persistence or occupancy/event writes."""
from collections import deque
from copy import deepcopy
import threading
import time
import uuid

from .store import APIError

QUALITY_FIELDS = ('signal_kcps_spad', 'ambient_kcps_spad', 'sigma_mm', 'enabled_spads_driver_units')


class PreviewHub:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.nodes = {}

    def _node(self, node):
        return self.nodes.setdefault(node, dict(contact=None, device_status=None, session=None,
            phase='idle', message='Wi-Fi viewer ready. Press Start live view.', frame=None,
            frame_at=None, frames_received=0, skipped_frames=0, history=deque(maxlen=20),
            deadline=0, lease=0, duration_seconds=110, stop_reason=None, boot=None))

    def _expire(self, n):
        now = self.clock()
        if n['session'] and (now >= n['deadline'] or now - n['lease'] >= 4):
            self._stop(n, 'Preview complete' if now >= n['deadline'] else 'Page connection expired')

    def _stop(self, n, reason):
        n.update(session=None, phase='stopped', message='Stopped · last Wi-Fi frame shown', stop_reason=reason)

    def control(self, node, action, seconds=110):
        with self.lock:
            n = self._node(node)
            self._expire(n)
            if action == 'start':
                if type(seconds) not in (int, float) or not 1 <= seconds <= 110:
                    raise APIError('Preview duration must be 1–110 seconds.')
                if n['session']:
                    raise APIError('A preview is already active.', 409)
                if n['contact'] is None or self.clock() - n['contact'] > 4:
                    raise APIError('No fresh Wi-Fi preview connection. Check the sensor power and network.', 409)
                if n['device_status'].get('sensor_ready') is not True:
                    raise APIError('The Wi-Fi sensor is connected but its distance readings are unavailable.', 409)
                n.update(session=str(uuid.uuid4()), phase='preflight', message='Connecting to the Wi-Fi sensor…',
                         frame=None, frame_at=None, frames_received=0, skipped_frames=0,
                         duration_seconds=seconds, deadline=self.clock()+seconds,
                         lease=self.clock(), stop_reason=None, boot=None)
                n['history'].clear()
            elif action == 'stop':
                self._stop(n, 'Stop pressed / page closed')
            elif action == 'heartbeat':
                if n['session']:
                    n['lease'] = self.clock()
            elif action != 'check':
                raise APIError('Unknown preview action.', 404)
            return {'ok': True}

    def receive(self, data, identity):
        node = data.get('node_id')
        if not isinstance(node, str) or node != identity or node == 'admin':
            raise APIError('Device credentials can only submit their own preview.', 403)
        status = data.get('device_status')
        if (data.get('preview_protocol') != 1 or not isinstance(status, dict)
                or status.get('resolution') != 16 or status.get('frequency_hz') != 10
                or status.get('ranging_mode') != 1):
            raise APIError('Expected native 4×4 / 10 Hz Wi-Fi preview protocol 1.')
        safe_status = {k: status[k] for k in ('resolution', 'frequency_hz', 'ranging_mode',
            'reset_reason', 'sensor_ready', 'recording', 'firmware', 'readback_error') if k in status}
        with self.lock:
            n = self._node(node)
            self._expire(n)
            n.update(contact=self.clock(), device_status=safe_status)
            frame = data.get('frame')
            # Frames in flight after Stop/expiry are discarded, never revive a session.
            if frame is not None and n['session'] and data.get('session') == n['session']:
                f = self._frame(frame)
                old = n['frame']
                if n['boot'] is not None and n['boot'] != f['boot']:
                    self._stop(n, 'Sensor restarted; press Start for a new preview')
                elif old and (f['frame'] <= old['frame'] or f['timestamp_ms'] <= old['timestamp_ms']):
                    raise APIError('Reordered Wi-Fi preview frame.', 409)
                else:
                    if old:
                        n['skipped_frames'] += f['frame'] - old['frame'] - 1
                    n.update(frame=f, frame_at=self.clock(), boot=f['boot'],
                             frames_received=n['frames_received']+1,
                             phase='live', message='Live over Wi-Fi')
                    n['history'].append(f['valid'])
            lease = max(0, min(3000, int((n['deadline']-self.clock())*1000))) if n['session'] else 0
            return {'ok': True, 'preview_control': {'session': n['session'], 'lease_ms': lease}}

    @staticmethod
    def _frame(frame):
        if not isinstance(frame, dict):
            raise APIError('Invalid preview frame.')
        try:
            uuid.UUID(frame['boot'])
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise APIError('Invalid preview boot identity.') from exc
        for k in ('frame', 'timestamp_ms'):
            if type(frame.get(k)) is not int or not 0 <= frame[k] < 2**63:
                raise APIError('Invalid preview frame identity.')
        f = {k: frame[k] for k in ('boot', 'frame', 'timestamp_ms')}
        ranges = {'depth_mm': (-32768, 32767), 'raw_status': (0, 255), 'targets': (0, 255)}
        for k, (lo, hi) in ranges.items():
            v = frame.get(k)
            if not isinstance(v, list) or len(v) != 16 or any(type(x) is not int or not lo <= x <= hi for x in v):
                raise APIError('Invalid native preview array: '+k)
            f[k] = list(v)
        q = frame.get('quality')
        if not isinstance(q, dict):
            raise APIError('Missing native quality arrays.')
        f['quality'] = {}
        for k in QUALITY_FIELDS:
            v = q.get(k)
            if not isinstance(v, list) or len(v) != 16 or any(type(x) is not int or not 0 <= x <= 2**32-1 for x in v):
                raise APIError('Invalid native quality array: '+k)
            f['quality'][k] = list(v)
        f['valid'] = [s == 5 and d > 0 and t > 0 for s, d, t in zip(f['raw_status'], f['depth_mm'], f['targets'])]
        return f

    def snapshot(self, node):
        with self.lock:
            n = self._node(node)
            self._expire(n)
            age = None if n['frame_at'] is None else round((self.clock()-n['frame_at'])*1000)
            contact_age = None if n['contact'] is None else round((self.clock()-n['contact'])*1000)
            active = n['session'] is not None
            online = contact_age is not None and contact_age <= 4000
            phase, message = n['phase'], n['message']
            if active and (not online or (age is not None and age > 1500)):
                phase, message = 'preflight', 'Wi-Fi stream delayed · last frame is stale'
            counts = [sum(row[z] for row in n['history']) for z in range(16)]
            return deepcopy(dict(transport='wifi', node_id=node, phase=phase, message=message,
                frame=n['frame'], frame_age_ms=age, frames_received=n['frames_received'],
                skipped_frames=n['skipped_frames'], device_status=n['device_status'],
                diagnostics_available=True, serial_closed=True, recording_off_verified=None,
                error=None, receipt=None, device_port='Wi-Fi · '+node,
                duration_seconds=n['duration_seconds'], stop_reason=n['stop_reason'],
                start_blocked=not online or (n['device_status'] or {}).get('sensor_ready') is not True,
                remaining_seconds=max(0, n['deadline']-self.clock()) if active else None,
                support_window_frames=len(n['history']), support_valid_counts=counts,
                reading_health_percent=100*sum(counts)/(16*len(n['history'])) if n['history'] else None,
                wifi_connected=online, contact_age_ms=contact_age, preview_max_hz=5))
