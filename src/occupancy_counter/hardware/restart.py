"""Operator-requested USB reset of the registered bench ESP32; never flashes it."""
from copy import deepcopy
import json
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
import uuid
from urllib.request import ProxyHandler, build_opener

from .store import APIError, ReadOnlyStore, utc_now


NODE = 'node-1'
PORT = '/dev/cu.usbserial-0001'
ALIASES = (PORT, '/dev/tty.usbserial-0001', '/dev/cu.SLAB_USBtoUART', '/dev/tty.SLAB_USBtoUART')
ACTIVE_PHASES = {'restarting', 'waiting_for_wifi'}


class RestartController:
    def __init__(self, root):
        self.root = Path(root)
        self.lock = threading.RLock()
        self.job = None
        self.last_request = None

    def snapshot(self):
        with self.lock:
            attached = Path(PORT).exists()
            supported = attached and (self.root / '.hardware-tools/flash-venv/bin/python').is_file()
            return dict(node_id=NODE, transport='usb', supported=supported,
                        reason='USB reset available for this ESP32.' if supported else 'Connect this ESP32 to the Mac by USB to enable restart.',
                        **deepcopy(self.job or {'phase': 'idle', 'message': ''}))

    def _node(self):
        state = ReadOnlyStore(self.root / 'data/hardware/tablepulse.sqlite3').state()
        return next(n for n in state['devices'] if n['node_id'] == NODE)

    def request(self, payload):
        if payload.get('node_id') != NODE or set(payload) != {'node_id', 'request_id'}:
            raise APIError('Choose the registered USB sensor. USB ports cannot be supplied by the browser.')
        try:
            request_id = str(uuid.UUID(payload['request_id']))
        except (ValueError, TypeError, AttributeError):
            raise APIError('A valid restart request ID is required.') from None
        with self.lock:
            if self.job and self.job['request_id'] == request_id:
                return self.snapshot()
            if self.job and self.job['phase'] in ACTIVE_PHASES:
                raise APIError('A sensor restart is already in progress.', 409)
            if self.last_request is not None and time.monotonic() - self.last_request < 30:
                raise APIError('Wait 30 seconds before requesting another restart.', 409)
            if not self.snapshot()['supported']:
                raise APIError('Connect this ESP32 to the Mac by USB before restarting.', 409)
            # Checking a running preview does not stop it or open a serial port.
            try:
                with build_opener(ProxyHandler({})).open('http://127.0.0.1:8770/api/state', timeout=1) as response:
                    preview = json.load(response)
                if preview.get('phase') in ('live', 'preflight', 'stopping'):
                    raise APIError('Stop the live zone preview before restarting the sensor.', 409)
            except (OSError, ValueError):
                raise APIError('The zone viewer could not be checked. Restore the workspace services before restarting.', 503) from None
            try:
                node = self._node()
                active = json.loads((self.root / 'firmware/ACTIVE_BUILD.json').read_text())
                diag = node['diagnostics']
                if node['firmware_version'] != active['firmware']:
                    raise APIError('The installed sensor firmware must be checked before USB restart.', 409)
                if node['state'] == 'calibrating' or diag.get('trace_recording'):
                    raise APIError('Finish calibration or stop recording before restarting.', 409)
                expected = dict(node_id=NODE, firmware=active['firmware'],
                                calibration=diag.get('config_version') or '',
                                calibrated=bool(diag.get('calibrated')))
            except (OSError, ValueError, KeyError, StopIteration, sqlite3.Error):
                raise APIError('The registered sensor records are unavailable.', 503) from None
            self.last_request = time.monotonic()
            self.job = dict(request_id=request_id, phase='restarting', requested_at=utc_now(),
                            message='Checking the attached ESP32 and restarting over USB…',
                            reset_confirmed=False)
            threading.Thread(target=self._run, args=(expected,), daemon=True).start()
            return self.snapshot()

    def _update(self, **values):
        with self.lock:
            self.job.update(values)

    def _run(self, expected):
        try:
            process = subprocess.run([
                str(self.root / '.hardware-tools/flash-venv/bin/python'),
                str(self.root / 'scripts/restart_sensor_usb.py')],
                input=json.dumps(expected), capture_output=True, text=True, timeout=25,
                cwd=self.root)
            result = json.loads(process.stdout)
            if process.returncode or result.get('reset_confirmed') is not True:
                raise APIError(result.get('error', 'USB restart could not be confirmed.'), 409)
            if result.get('verification_error'):
                self._update(phase='error', reset_confirmed=True, finished_at=utc_now(),
                             message='ESP32 restarted, but the follow-up check failed: ' + result['verification_error'])
                return
            self._update(phase='waiting_for_wifi', reset_confirmed=True,
                         message='ESP32 restart confirmed over USB. Waiting for a fresh Wi-Fi heartbeat…')
            deadline = time.monotonic() + 40
            while time.monotonic() < deadline:
                node = self._node()
                observed = node.get('observed_at') or ''
                if node['online'] and observed > result['reset_at']:
                    ready = node['diagnostics'].get('sensor_ready') is True and node['state'] == 'ready'
                    self._update(phase='complete', finished_at=utc_now(),
                                 message='Sensor restarted and reconnected. ' + (
                                     'Check measurements and verify the room count before relying on it.' if ready else
                                     'The sensor still reports a fault; see the checks below.'))
                    return
                time.sleep(.5)
            self._update(phase='complete', finished_at=utc_now(),
                         message='ESP32 restarted over USB, but Wi-Fi has not reconnected. Check the local network and choose Check again.')
        except APIError as exc:
            self._update(phase='error', finished_at=utc_now(), message=str(exc))
        except (OSError, ValueError, KeyError, StopIteration, sqlite3.Error, subprocess.TimeoutExpired):
            self._update(phase='error', finished_at=utc_now(),
                         message='Restart outcome could not be confirmed. Check sensor status before trying again.')


def parse_status(lines):
    """Accept only the device's status lines; never expose arbitrary serial output."""
    status = trace = None
    for line in lines:
        if line.startswith(('node=', 'trace_recording=')):
            fields = dict(part.split('=', 1) for part in line.split() if '=' in part)
            if line.startswith('node='):
                status = fields
            else:
                trace = fields
    return status, trace


def validate_status(status, trace, expected, *, before_reset=True):
    if not status or not trace or status.get('node') != NODE or status.get('firmware') != expected['firmware']:
        raise APIError('The attached USB device did not confirm the registered node and firmware.', 409)
    if trace.get('trace_recording') != '0':
        raise APIError('Stop the sensor recording before restarting.', 409)
    if before_reset and status.get('queued') != '0':
        raise APIError('Wait for buffered events to upload before restarting.', 409)
    if status.get('calibrated') != '1' or not expected['calibrated']:
        raise APIError('Finish sensor calibration before requesting a USB restart.', 409)
    if trace.get('config') != expected['calibration']:
        raise APIError('Sensor calibration does not match the registered record. Check the sensor before restarting.', 409)


def reset_usb(expected):
    """Runs only in the existing hardware Python after an explicit operator request."""
    import fcntl
    import hashlib
    import serial
    from serial.tools.list_ports import comports
    from esptool.reset import HardReset

    if expected.get('node_id') != NODE:
        raise APIError('Unknown USB reset target.')
    ports = [p for p in comports() if p.device == PORT and p.vid == 0x10C4
             and p.pid == 0xEA60 and p.serial_number == '0001']
    if len(ports) != 1:
        raise APIError('The registered ESP32 USB adapter is not attached.', 409)
    canonical = PORT.replace('/dev/cu.', '/dev/tty.')
    lock_path = '/private/tmp/tablepulse-raw8-live-' + hashlib.sha256(canonical.encode()).hexdigest()[:16] + '.lock'
    with open(lock_path, 'a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise APIError('The USB sensor is in use. Stop its recorder or serial viewer first.', 409) from None
        handles = subprocess.run(['/usr/sbin/lsof', '-t', *ALIASES], capture_output=True, text=True, timeout=3)
        if handles.returncode != 1 or handles.stdout or handles.stderr:
            raise APIError('The USB sensor is in use or its ownership could not be checked.', 409)
        # Set inactive reset/boot lines BEFORE opening, avoiding an implicit reset.
        connection = serial.Serial(port=None, baudrate=115200, timeout=.1, write_timeout=1, exclusive=True)
        connection.dtr = False
        connection.rts = False
        connection.port = PORT
        try:
            connection.open()
            def status_read(seconds=3):
                connection.write(b's\n')
                deadline = time.monotonic() + seconds
                lines = []
                while time.monotonic() < deadline:
                    line = connection.readline(4096).decode(errors='replace').strip()
                    if line.startswith('TRACE,') or line.startswith('TRACE_BEGIN,'):
                        raise APIError('A sensor trace is running. Stop recording before restarting.', 409)
                    lines.append(line)
                    status, trace = parse_status(lines)
                    if status and trace:
                        return status, trace
                raise APIError('The USB sensor did not answer its status check. Use the physical restart guide.', 409)
            before, trace = status_read()
            validate_status(before, trace, expected)
            # Recheck immediately before reset; no configuration/calibration commands.
            before, trace = status_read()
            validate_status(before, trace, expected)
            reset_at = utc_now()
            HardReset(connection).reset()
            deadline = time.monotonic() + 12
            boot_seen = startup_seen = False
            while time.monotonic() < deadline:
                line = connection.readline(4096).decode(errors='replace').strip()
                boot_seen |= 'rst:0x' in line
                startup_seen |= line.startswith(NODE + ' ' + expected['firmware'] + ' ')
                if boot_seen and startup_seen:
                    break
            if not boot_seen or not startup_seen:
                raise APIError('Reset signal sent, but the expected firmware boot was not confirmed. Check sensor status before retrying.', 409)
            try:
                after, after_trace = status_read()
                validate_status(after, after_trace, expected, before_reset=False)
            except APIError as exc:
                return dict(reset_confirmed=True, reset_at=reset_at, verification_error=str(exc), serial_closed=True)
            return dict(reset_confirmed=True, reset_at=reset_at, firmware=after['firmware'],
                        calibration_preserved=True, queued_events=int(after.get('queued', 0)), serial_closed=True)
        finally:
            connection.close()
