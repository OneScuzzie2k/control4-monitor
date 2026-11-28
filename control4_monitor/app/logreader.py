"""Opt-in, pinned-host-key SFTP log reader. Never executes remote commands."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import socket
import stat
import threading
import time


def fingerprint(key):
    return 'SHA256:' + base64.b64encode(hashlib.sha256(key.asbytes()).digest()).decode().rstrip('=')


def transport(host):
    import paramiko
    sock = socket.create_connection((host, 22), timeout=5)
    try:
        session = paramiko.Transport(sock)
        session.banner_timeout = session.auth_timeout = 5
        session.start_client(timeout=5)
        return session
    except Exception:
        sock.close()
        raise


def inspect_host(host):
    session = transport(host)
    try:
        return fingerprint(session.get_remote_server_key())
    finally:
        session.close()


def read_logs(sftp, offsets):
    """Bound reads, handle truncation/rotation, and use only read operations."""
    candidates = []
    for folder in ('/var/log', '/var/log/debug'):
        try:
            for entry in sftp.listdir_attr(folder):
                if stat.S_ISREG(entry.st_mode) and re.fullmatch(
                        r'(?:zap|zserver2|ioserver|director|c4faultd|messages|syslog|kern)(?:\.log)?', entry.filename):
                    candidates.append(folder + '/' + entry.filename)
        except OSError:
            continue
    messages, available, budget = [], [], 65536
    for path in sorted(candidates)[:16]:
        if budget <= 0:
            break
        try:
            with sftp.open(path, 'rb') as stream:
                size = stream.stat().st_size
                head = stream.read(min(32, size))
                previous = offsets.get(path)
                # Growing short files may change their initial prefix.
                rotated = previous and (size < previous[0] or not head.startswith(previous[1]))
                start = max(0, size - 16384) if previous is None or rotated else previous[0]
                skipped = size - start > min(budget, 16384)
                if skipped:
                    start = max(start, size - min(budget, 16384))
                stream.seek(start)
                data = stream.read(min(budget, 16384))
                offsets[path] = (start + len(data), head)
                budget -= len(data)
                available.append(path)
                if data:
                    text = re.sub(r'[\x00-\x08\x0b-\x1f\x7f]', '', data.decode('utf-8', errors='replace'))
                    messages.append(dict(path=path, message=text, initial_tail=previous is None,
                                         rotated=bool(rotated), skipped_bytes=skipped,
                                         timestamp_note='Collection time; device timestamps remain in message'))
        except OSError:
            continue
    return messages, available


class LogReader:
    def __init__(self, monitor, directory):
        self.monitor = monitor
        self.path = directory / 'log_credentials.json'
        self.lock = threading.RLock()
        self.credentials = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.states, self.offsets = {}, {}

    def target(self, device_id):
        with self.monitor.lock:
            device = next((d for d in self.monitor.devices if d.id == device_id), None)
        if device is None:
            raise ValueError('Unknown device')
        return device

    def status(self, device_id):
        with self.lock:
            return self.states.get(device_id, dict(state='Waiting for first connection' if device_id in self.credentials else 'Not configured'))

    def persist(self):
        temporary = self.path.with_suffix('.tmp')
        # Credentials never enter options, API responses, evidence, or exports.
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(self.credentials, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)

    def connect(self, device, credentials):
        import paramiko
        session = transport(device.host)
        try:
            if fingerprint(session.get_remote_server_key()) != credentials['fingerprint']:
                raise ValueError('SSH host key changed. Verify the controller identity before reconnecting.')
            session.auth_password(credentials['username'], credentials['password'], fallback=False)
            channel = session.open_session(timeout=5)
            channel.settimeout(5)
            channel.invoke_subsystem('sftp')
            return session, paramiko.SFTPClient(channel)
        except Exception:
            session.close()
            raise

    def configure(self, payload):
        device = self.target(payload.get('device'))
        action = payload.get('action')
        if action == 'inspect':
            return dict(fingerprint=inspect_host(device.host))
        with self.lock:
            if action == 'disconnect':
                self.credentials.pop(device.id, None)
                self.persist()
                self.states[device.id] = dict(state='Not configured')
                self.offsets.pop(device.id, None)
                return dict(state='Not configured')
            if action != 'connect' or payload.get('confirmed') is not True:
                raise ValueError('Confirm the host key and local credential storage first')
            username, password = payload.get('username', ''), payload.get('password', '')
            pin = payload.get('fingerprint', '')
            if not re.fullmatch(r'[a-zA-Z0-9_.-]{1,64}', username) or not isinstance(password, str) or not 1 <= len(password) <= 512:
                raise ValueError('Enter a valid SSH username and password')
            if not re.fullmatch(r'SHA256:[A-Za-z0-9+/]{43}', pin):
                raise ValueError('Inspect and verify the SSH host key first')
            credentials = dict(username=username, password=password, fingerprint=pin)
            session, sftp = self.connect(device, credentials)
            try:
                messages, available = read_logs(sftp, {})
                if not available:
                    raise ValueError('SFTP connected, but no supported readable logs were found. Check account permissions and log paths.')
            finally:
                sftp.close()
                session.close()
            self.credentials[device.id] = credentials
            self.persist()
            self.states[device.id] = dict(state='Connected; waiting for first collection', paths=available)
            return self.states[device.id]

    def poll(self, device_id):
        with self.lock:
            credentials = self.credentials.get(device_id)
            if not credentials:
                return
            device = self.target(device_id)
            session, sftp = self.connect(device, credentials)
            try:
                messages, paths = read_logs(sftp, self.offsets.setdefault(device_id, {}))
            finally:
                sftp.close()
                session.close()
            now = time.time()
            for message in messages:
                self.monitor.store.add(device_id, 'device_log', message, now)
            self.states[device_id] = dict(state='Collecting' if paths else 'No supported readable logs', paths=paths, last_poll=now)
            if messages:
                with self.monitor.lock:
                    if device_id in self.monitor.status:
                        self.monitor.status[device_id]['last_syslog'] = now

    def worker(self):
        due = {}
        while not self.monitor.stop.wait(1):
            with self.lock:
                targets = list(self.credentials)
            for device_id in targets:
                if self.monitor.stop.is_set():
                    return
                if time.monotonic() < due.get(device_id, 0):
                    continue
                try:
                    self.poll(device_id)
                    delay = 30
                except Exception:
                    # Avoid logging exception text: third-party errors can contain credentials.
                    with self.lock:
                        self.states[device_id] = dict(state='Connection failed; check credentials, host key, permissions or SFTP support')
                    delay = 300
                due[device_id] = time.monotonic() + delay
