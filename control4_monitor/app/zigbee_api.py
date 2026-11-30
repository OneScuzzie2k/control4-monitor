"""Read-only native Zigbee status, using renewable Control4 account authorization."""
from __future__ import annotations

import asyncio
import hashlib
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import ssl
import threading
import time
from urllib.parse import urlencode

from control4logs import open_connection

INTERVAL = 30
MAX_RESPONSE = 2 * 1024 * 1024
NETWORK_PATH = '/api/v1/items/network?' + urlencode({'filter':
    'id,name,bindings.address,bindings.type,connections.address,connections.port'})


class AccessFailure(Exception):
    """Safe message only; never retain upstream exception text or responses."""


class AuthorizationFailure(AccessFailure):
    pass


class CertificateFailure(AccessFailure):
    pass


def classify_server(row):
    if not isinstance(row, dict):
        return 'unknown'
    if (row.get('zapEnabled') == 0 and row.get('zapIsCoordinator') == 0 and
            row.get('zserverUserStateEx') == 'Not Running'):
        return 'disabled'
    if row.get('zapEnabled') not in (1, True):
        return 'unknown'
    # meshStatus=-1 occurs on running controllers; it is not a failure indicator.
    if (row.get('zapStatusEx') == 'Running' and
            row.get('zserverEnabledEx') == 'Running' and
            row.get('foundRunningZserver') is True):
        return 'running'
    if (row.get('zapStatusEx') == 'Not Running' or
            row.get('zserverEnabledEx') == 'Not Running' or
            row.get('foundRunningZserver') is False):
        return 'failure'
    return 'unknown'


def match_controllers(devices, items, server_ids):
    """Exact numeric IP matching only. Never guess from duplicate model names."""
    matches = {}
    if not isinstance(items, list):
        return matches
    for device in devices:
        ids = set()
        for item in items:
            if not isinstance(item, dict) or type(item.get('id')) is not int or item['id'] not in server_ids:
                continue
            addresses = [entry.get('address') for field in ('bindings', 'connections')
                         for entry in item.get(field, []) if isinstance(entry, dict)]
            for address in addresses:
                try:
                    if str(ipaddress.ip_address(address)) == device.host:
                        ids.add(item['id'])
                except (ValueError, TypeError):
                    pass
        if len(ids) == 1:
            matches[device.id] = ids.pop()
    # Ambiguous shared addresses must be reviewed explicitly in the UI.
    duplicates = {value for value in matches.values() if list(matches.values()).count(value) > 1}
    return {key:value for key,value in matches.items() if value not in duplicates}


def common_name(host, pin=None):
    connection, _ = open_connection(host, pin)
    try:
        connection.sendall(b'commonname\n')
        data, deadline = b'', time.monotonic() + 8
        while len(data) < 4096 and time.monotonic() < deadline:
            block = connection.recv(4096)
            if not block:
                break
            data += block
            if re.search(rb'(?:^|\n)OK\r?\n', data):
                break
        names = [line.strip() for line in data.decode(errors='replace').splitlines()
                 if re.fullmatch(r'[A-Za-z0-9_-]{6,160}', line.strip()) and line.strip() not in ('ERROR',)]
        if len(names) != 1:
            raise AccessFailure('Could not read the Director identity')
        return names[0]
    finally:
        connection.close()


def connection(host, pin=None):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    client = http.client.HTTPSConnection(host, 443, context=context, timeout=10)
    try:
        client.connect()
        fingerprint = hashlib.sha256(client.sock.getpeercert(binary_form=True)).hexdigest()
        if pin and not secrets.compare_digest(fingerprint, pin):
            raise CertificateFailure('Director certificate changed; verify it before reconnecting')
        return client, fingerprint
    except Exception:
        client.close()
        raise


def get_json(host, pin, token, path):
    if path not in ('/api/v1/zigbee', NETWORK_PATH):
        raise ValueError('Unsupported diagnostic request')
    client, _ = connection(host, pin)
    try:
        client.request('GET', path, headers={'Authorization':'Bearer '+token, 'Accept':'application/json'})
        response = client.getresponse()
        data = response.read(MAX_RESPONSE + 1)
        if response.status in (401, 403):
            raise AuthorizationFailure('Control4 diagnostic authorization expired or was denied')
        if response.status != 200 or len(data) > MAX_RESPONSE:
            raise AccessFailure('Director did not return a bounded diagnostic response')
        return json.loads(data)
    finally:
        client.close()


async def authorize(name, account_token=None, email=None, password=None):
    import aiohttp
    from pyControl4.account import C4Account
    # The library can log entire failed cloud responses. Disable those loggers.
    logging.getLogger('pyControl4.account').disabled = True
    async def no_redirect(*args):
        raise AccessFailure('Unexpected redirect from Control4 authentication')
    trace = aiohttp.TraceConfig()
    trace.on_request_redirect.append(no_redirect)
    async with aiohttp.ClientSession(trust_env=False, trace_configs=[trace],
            connector=aiohttp.TCPConnector(force_close=True),
            timeout=aiohttp.ClientTimeout(total=15)) as session:
        account = C4Account(email or '', password or '', session)
        try:
            if account_token:
                account.account_bearer_token = account_token
            else:
                account_token = await account.get_account_bearer_token()
            auth = await account.get_director_bearer_token(name)
            seconds = auth.get('validSeconds')
            if not isinstance(seconds, (int, float)) or not 60 <= seconds <= 604800:
                raise AccessFailure('Control4 returned an invalid authorization lifetime')
            return account_token, auth['token'], time.time() + seconds - 60
        finally:
            account.password = ''
            account.account_bearer_token = ''


class ZigbeeAPI:
    def __init__(self, monitor, directory):
        self.monitor = monitor
        self.path = directory / 'zigbee_credentials.json'
        self.lock = threading.RLock()
        self.operation = threading.Lock()
        self.cfg = json.loads(self.path.read_text()) if self.path.exists() else {}
        self.token, self.refresh_at = None, 0
        self.servers, self.mapping = {}, {}
        self.last_poll = None
        self.last_error = None
        self.state = 'Connecting' if self.cfg.get('enabled') else 'Not connected'

    def status(self):
        with self.lock:
            return dict(enabled=bool(self.cfg.get('enabled')), state=self.state,
                        director=self.cfg.get('director'), last_poll=self.last_poll,
                        interval_seconds=INTERVAL, mappings=dict(self.mapping),
                        last_error=self.last_error,
                        servers=[dict(id=key, name=value.get('name', ''),
                                      state=classify_server(value), channel=value.get('zserverChannel'))
                                 for key,value in self.servers.items()])

    def persist(self):
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(self.cfg, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)

    def controllers(self):
        with self.monitor.lock:
            return [device for device in self.monitor.devices if device.kind == 'controller']

    def configure(self, payload):
        with self.operation:
            if payload.get('action') == 'disconnect':
                with self.lock:
                    self.cfg = {}
                    self.token = None
                    self.refresh_at = 0
                    self.mapping, self.servers = {}, {}
                    self.state = 'Not connected'
                    self.persist()
                self.monitor.zigbee.clear_live()
                return self.status()
            if payload.get('action') == 'map':
                mappings = payload.get('mappings')
                valid = {device.id for device in self.controllers()}
                if not isinstance(mappings, dict) or any(key not in valid or type(value) is not int or value not in self.servers for key,value in mappings.items()):
                    raise ValueError('Choose a discovered Director ID for each controller')
                if len(set(mappings.values())) != len(mappings):
                    raise ValueError('A Director ID can only be mapped to one controller')
                with self.lock:
                    self.cfg['manual_mappings'] = mappings
                    self.persist()
                self._poll()
                return self.status()
            if payload.get('action') != 'connect' or payload.get('consent') is not True:
                raise ValueError('Confirm local storage of the renewable account token')
            director = next((device for device in self.controllers() if device.id == payload.get('director')), None)
            email, password = payload.get('email'), payload.get('password')
            if not director or not isinstance(email,str) or not 3 <= len(email) <= 320 or not isinstance(password,str) or not 1 <= len(password) <= 512:
                raise ValueError('Choose the main Director and enter the Control4 account login')
            stage = 'Director identity'
            try:
                native = self.monitor.control4_logs.status(director.id)
                name = common_name(director.host, native.get('certificate_sha256'))
                client, pin = connection(director.host)
                client.close()
                stage = 'Control4 sign-in or authorization'
                account_token, token, refresh_at = asyncio.run(authorize(name, email=email.strip(), password=password))
                stage = 'live Zigbee access'
                rows = get_json(director.host, pin, token, '/api/v1/zigbee')
                self.validate_rows(rows)
            except Exception as error:
                if isinstance(error, AccessFailure):
                    raise
                raise AccessFailure(f'{stage} failed ({type(error).__name__}); no password was saved') from None
            with self.lock:
                self.cfg = dict(enabled=True, director=director.id, host=director.host,
                                common_name=name, pin=pin, account_token=account_token,
                                manual_mappings={})
                self.token, self.refresh_at = token, refresh_at
                self.persist()
            self._poll(rows)
            return self.status()

    @staticmethod
    def validate_rows(rows):
        if (not isinstance(rows,list) or len(rows)>256 or any(not isinstance(row,dict) or
                type(row.get('id')) is not int or row['id'] <= 0 for row in rows) or
                len({row['id'] for row in rows}) != len(rows)):
            raise AccessFailure('Director returned an unrecognized Zigbee server list')

    def _poll(self, rows=None):
        with self.lock:
            cfg = dict(self.cfg)
        if not cfg.get('enabled'):
            return
        devices = self.controllers()
        if not any(device.id == cfg['director'] and device.host == cfg['host'] for device in devices):
            raise AccessFailure('Configured Director was removed or changed')
        if not self.token or time.time() >= self.refresh_at:
            _, self.token, self.refresh_at = asyncio.run(authorize(cfg['common_name'], cfg['account_token']))
        if rows is None:
            rows = get_json(cfg['host'], cfg['pin'], self.token, '/api/v1/zigbee')
        self.validate_rows(rows)
        servers = {row['id']:row for row in rows}
        try:
            items = get_json(cfg['host'], cfg['pin'], self.token, NETWORK_PATH)
            if isinstance(items,dict):
                items = items.get('items', [])
            mapping = match_controllers(devices, items, servers)
        except Exception:
            mapping = {}  # Explicit mapping remains available if inventory is restricted.
        mapping.update({key:value for key,value in cfg.get('manual_mappings',{}).items()
                        if key in {device.id for device in devices} and value in servers})
        duplicates = {value for value in mapping.values() if list(mapping.values()).count(value)>1}
        mapping = {key:value for key,value in mapping.items() if value not in duplicates}
        now = time.time()
        for device in devices:
            row = servers.get(mapping.get(device.id))
            state = classify_server(row)
            self.monitor.zigbee.set_live(device.id, state, now,
                director_id=mapping.get(device.id), channel=row.get('zserverChannel') if row else None)
            safe = dict(state=state, director_id=mapping.get(device.id),
                        channel=row.get('zserverChannel') if row else None)
            self.monitor.store.add(device.id, 'zigbee_status', safe, now)
            if state == 'failure':
                self.monitor.store.incident(device.id,
                    'Live Control4 query reports stopped Zigbee services', now, trigger='zigbee')
            elif state == 'running' and self.monitor.zigbee.status(device.id,now)['state'] == 'working':
                self.monitor.store.recover(device.id, now, trigger='zigbee')
        with self.lock:
            self.mapping, self.servers = mapping, servers
            self.last_poll = now
            self.last_error = None
            self.state = ('Connected; checking every 30 seconds' if len(mapping) == len(devices)
                          else 'Connected; review controller mappings below')

    def poll_failed(self, error):
        """A transport blip is not token expiry or a controller failure."""
        kind = type(error).__name__
        auth_failed = isinstance(error, AuthorizationFailure) or kind in ('Unauthorized','BadToken','BadCredentials')
        if auth_failed:
            self.token, self.refresh_at = None, 0
        delay = 300 if isinstance(error, CertificateFailure) or kind in ('Unauthorized','BadToken','BadCredentials') else INTERVAL
        with self.lock:
            self.last_error = dict(type=kind, at=time.time())
            self.state = f'Live check failed ({kind}); retrying in {delay} seconds. Last readings expire after 75 seconds.'
        if isinstance(error, CertificateFailure):
            for device in self.controllers():
                self.monitor.zigbee.set_live(device.id, 'unknown', time.time())
        # Keep the original observation timestamp. The health model expires it;
        # replacing it with "unknown now" both hides brief drops and delays recovery.
        return delay

    def worker(self):
        while not self.monitor.stop.is_set():
            delay = INTERVAL
            if self.cfg.get('enabled'):
                with self.operation:
                    try:
                        self._poll()
                    except Exception as error:
                        delay = self.poll_failed(error)
            if self.monitor.stop.wait(delay):
                return
