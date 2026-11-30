"""Read-only Control4 3.x System Manager TLS log streams; no SSH accounts."""
from __future__ import annotations

import collections
from datetime import datetime
import hashlib
import json
import os
import re
import socket
import ssl
import threading
import time

PATHS = ('/var/log/debug/zap.log', '/var/log/debug/zserver.log',
         '/var/log/debug/network.log', '/var/log/log/kernel.log',
         '/var/log/debug/watchdog.log', '/var/log/log/thermal.txt')


def failure_reason(error):
    if isinstance(error, ConnectionResetError):
        return 'connection_reset'
    if isinstance(error, ConnectionRefusedError):
        return 'connection_refused'
    if isinstance(error, (TimeoutError, socket.timeout)):
        return 'connection_timeout'
    if isinstance(error, ssl.SSLError):
        return 'tls_error'
    if isinstance(error, ValueError):
        return 'certificate_or_protocol_rejected'
    if isinstance(error, OSError) and str(error) == 'Stream closed':
        return 'stream_closed_by_peer'
    if isinstance(error, OSError) and str(error) == 'Log stream unavailable':
        return 'log_unavailable'
    return type(error).__name__  # No addresses, certificates or raw exception text.


def open_connection(host, pin=None):
    # These controllers use self-signed certificates. Pin the first LAN contact;
    # subsequent sessions must match before any management command is sent.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    raw = socket.create_connection((host, 5810), timeout=5)
    try:
        connection = context.wrap_socket(raw, server_hostname=host)
        fingerprint = hashlib.sha256(connection.getpeercert(binary_form=True)).hexdigest()
        if pin and fingerprint != pin:
            connection.close()
            raise ValueError('Control4 TLS certificate changed; reconnect only after verifying the device')
        connection.settimeout(2)
        return connection, fingerprint
    except Exception:
        raw.close()
        raise


def query_loggers(connection):
    connection.sendall(b'log\n')
    result, deadline = b'', time.monotonic() + 8
    while len(result) < 32768 and time.monotonic() < deadline:
        block = connection.recv(4096)
        if not block:
            break
        result += block
        if re.search(rb'(?:^|\n)OK\r?\n', result):
            break
    if b'Logger' not in result or b'Destination' not in result:
        raise ValueError('This device did not return a compatible System Manager logger list')
    return result.decode('utf-8', errors='replace')


def event_reason(message, now):
    """Do not create incidents from old log tails replayed on connection."""
    match = re.match(r'(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d(?:\.\d+)?)(?:\s*(\+\d\d:?\d\d|Z))?', message)
    if not match:
        return None
    try:
        timestamp = datetime.fromisoformat(match[1] + 'T' + match[2] + (match[3] or '+00:00').replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None
    if not 0 <= now - timestamp <= 120:
        return None
    if re.search(r'(?i)eth0.*(?:link is not ready|link.*down)|eth0 NIC Link is Up', message):
        return 'Controller Ethernet link changed; inspect device logs'
    if re.search(r'(?i)\bFATAL:|\b(?:crit|alert|emerg)\b|kernel panic|out of memory|segfault', message):
        return 'Controller critical log event; inspect device logs'
    if re.search(r'(?i)\bERROR:.*(?:ZapClient|Ezsp|NcpInterface|Em357|Zserver)', message):
        return 'Controller Zigbee error event; inspect device logs'
    return None


class Control4Logs:
    def __init__(self, monitor, directory):
        self.monitor = monitor
        self.path = directory / 'control4_log_connections.json'
        self.lock = threading.RLock()
        self.connections = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.states, self.stream_states = {}, {}
        self.failed_streams = set()
        self.generation = collections.defaultdict(int)
        self.seen = collections.defaultdict(lambda: collections.deque(maxlen=256))

    def target(self, device_id):
        with self.monitor.lock:
            device = next((d for d in self.monitor.devices if d.id == device_id), None)
        if device is None:
            raise ValueError('Unknown device')
        return device

    def status(self, device_id):
        with self.lock:
            configured = self.connections.get(device_id)
            streams = {p: dict(s) for (d, p), s in self.stream_states.items() if d == device_id}
            streaming = sum(s.get('state') == 'Streaming' for s in streams.values())
            state = f'{streaming} / {len(PATHS)} log streams connected' if configured and streams else self.states.get(device_id, 'Connecting' if configured else 'Not connected')
            return dict(state=state,
                        enabled=bool(configured), streams=streams,
                        certificate_sha256=configured.get('pin') if configured else None)

    def configure(self, payload):
        device = self.target(payload.get('device'))
        if payload.get('action') == 'disconnect':
            with self.lock:
                self.connections.pop(device.id, None)
                self.generation[device.id] += 1
                self.states[device.id] = 'Not connected'
                for key in list(self.stream_states):
                    if key[0] == device.id:
                        del self.stream_states[key]
                self.persist()
            return self.status(device.id)
        if payload.get('action') != 'connect':
            raise ValueError('Invalid connection action')
        with self.lock:
            existing = self.connections.get(device.id)
        connection, pin = open_connection(device.host, existing.get('pin') if existing else None)
        try:
            query_loggers(connection)
        finally:
            connection.close()
        with self.lock:
            self.connections[device.id] = dict(pin=pin)
            self.generation[device.id] += 1
            self.states[device.id] = 'Starting read-only log streams'
            self.persist()
        return self.status(device.id)

    def persist(self):
        temporary = self.path.with_suffix('.tmp')
        with temporary.open('w') as stream:
            json.dump(self.connections, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)

    def active(self, device_id, generation):
        with self.lock:
            configured = device_id in self.connections and self.generation[device_id] == generation
        with self.monitor.lock:
            exists = device_id in self.monitor.status
        return configured and exists and not self.monitor.stop.is_set()

    def record(self, device_id, path, line, replayed=False, truncated=False):
        message = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', line.decode('utf-8', errors='replace')).strip()
        if not message or message == 'OK':
            return
        digest = hashlib.sha256(line).digest()
        key = (device_id, path)
        with self.lock:
            if replayed and digest in self.seen[key]:
                return
            self.seen[key].append(digest)
        now = time.time()
        self.monitor.store.add(device_id, 'device_log', dict(source='control4_management', path=path,
            message=message, possibly_truncated=truncated, collection_time=now), now)
        signal = self.monitor.zigbee.observe(device_id, message, now) if path in PATHS[:2] else None
        if signal:
            kind, stamp = signal
            if kind == 'failure':
                self.monitor.store.incident(device_id,
                    'Zigbee fault observed; sustained failures required for a phone alert', now, trigger='zigbee')
            else:
                self.monitor.store.recover(device_id, now, trigger='zigbee')
            self.monitor.store.add(device_id, 'zigbee', dict(
                observation=kind, log_time=stamp, **self.monitor.zigbee.status(device_id, now)), now)
        reason = event_reason(message, now)
        if reason and not signal:
            self.monitor.store.incident(device_id, reason, now, trigger='device_log')
        with self.monitor.lock:
            if device_id in self.monitor.status:
                self.monitor.status[device_id]['last_syslog'] = now
        with self.lock:
            state = self.stream_states.setdefault(key, {})
            state['last_message'] = now
            state['messages'] = state.get('messages', 0) + 1

    def stream(self, device_id, path, generation):
        key = (device_id, path)
        ever_streamed = False
        while self.active(device_id, generation):
            connection = None
            retry_delay = 1
            try:
                device = self.target(device_id)
                with self.lock:
                    pin = self.connections[device_id]['pin']
                    self.stream_states[key] = dict(state='Connecting')
                connection, _ = open_connection(device.host, pin)
                connection.sendall(('tail ' + path + '\n').encode())
                with self.lock:
                    self.stream_states[key]['state'] = 'Streaming'
                pending, first, received_log = b'', True, False
                renew_at = time.monotonic() + 300  # Refresh paths after server-side rotation.
                second, count = int(time.monotonic()), 0
                while self.active(device_id, generation) and time.monotonic() < renew_at:
                    try:
                        data = connection.recv(8192)
                    except socket.timeout:
                        continue  # Quiet log: the TLS connection remains open.
                    if not data:
                        raise OSError('Stream closed')
                    pending += data.replace(b'\x00', b'')  # System Manager heartbeat.
                    if re.search(rb'(?:^|\n)ERROR\r?\n', pending) or b'Invalid command' in pending or b'No such file' in pending:
                        raise OSError('Log stream unavailable')
                    if data.strip(b'\x00\r\n '):
                        ever_streamed = True
                        if not received_log:
                            self.stream_recovered(device_id, path)
                            received_log = True
                    while b'\n' in pending:
                        line, pending = pending.split(b'\n', 1)
                        current = int(time.monotonic())
                        if current != second:
                            second, count = current, 0
                        count += 1
                        if count <= 40:
                            self.record(device_id, path, line[:8192], first, len(line) > 8192)
                        else:
                            with self.lock:
                                state = self.stream_states[key]
                                state['dropped_lines'] = state.get('dropped_lines', 0) + 1
                    if len(pending) > 8192:
                        self.record(device_id, path, pending[:8192], first, True)
                        pending = b''
                    first = False
            except Exception as error:
                retry_delay = 60
                if ever_streamed and self.active(device_id, generation):
                    self.stream_failed(device_id, path, failure_reason(error))
                with self.lock:
                    if self.generation[device_id] == generation:
                        self.stream_states[key] = dict(state='Unavailable; retrying in 60 seconds')
            finally:
                if connection:
                    connection.close()
            for _ in range(retry_delay):
                if not self.active(device_id, generation) or self.monitor.stop.wait(1):
                    return

    def stream_failed(self, device_id, path, reason='unspecified'):
        key = (device_id, path)
        with self.lock:
            if key in self.failed_streams:
                return
            self.failed_streams.add(key)
        now = time.time()
        self.monitor.store.add(device_id, 'log_connection', dict(event='disconnected', path=path,
                                                              reason=reason, controller_offline_confirmed=False), now)
        self.monitor.store.incident(device_id,
            'Established Control4 log connection lost; inspect preserved logs and network checks',
            now, trigger='management')

    def stream_recovered(self, device_id, path):
        key = (device_id, path)
        with self.lock:
            was_failed = key in self.failed_streams
            self.failed_streams.discard(key)
            remaining = any(d == device_id for d, _ in self.failed_streams)
        if was_failed:
            self.monitor.store.add(device_id, 'log_connection', dict(event='reconnected', path=path))
        if not remaining:
            self.monitor.store.recover(device_id, trigger='management')

    def worker(self):
        threads = {}
        while not self.monitor.stop.wait(1):
            with self.lock:
                configured = [(d, self.generation[d]) for d in self.connections]
            for device_id, generation in configured:
                if not self.active(device_id, generation):
                    continue
                for path in PATHS:
                    key = (device_id, path, generation)
                    if key not in threads:
                        thread = threading.Thread(target=self.stream, args=key, daemon=True)
                        threads[key] = thread
                        thread.start()
                with self.lock:
                    self.states[device_id] = 'Connected; see individual log streams'
            threads = {k: t for k, t in threads.items() if t.is_alive()}
        for thread in threads.values():
            thread.join(timeout=3)
