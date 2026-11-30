"""Send saved controller incidents to a local HA phone-notification automation."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import threading
import time
from urllib.parse import urlsplit
import urllib.request
from zigbee import CONFIRM_SECONDS as ZIGBEE_CONFIRM_SECONDS

CONFIRM_SECONDS = 60


def validate_url(value):
    parsed = urlsplit(value)
    try:
        address = ipaddress.ip_address(parsed.hostname or '')
        local = address.is_private and not (address.is_multicast or address.is_unspecified)
    except ValueError:
        local = parsed.hostname == 'localhost'
    if not (parsed.scheme in ('http', 'https') and local and parsed.port != 0 and
            re.fullmatch(r'/api/webhook/[A-Za-z0-9_-]{16,128}', parsed.path) and
            not (parsed.username or parsed.password or parsed.query or parsed.fragment)):
        raise ValueError('Use a local HA IP address and /api/webhook/<webhook ID> URL')
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        raise OSError('Webhook redirects are not allowed')


class Notifications:
    def __init__(self, monitor, directory):
        self.monitor = monitor
        self.path = directory / 'notifications.json'
        self.lock = threading.RLock()
        self.cfg = json.loads(self.path.read_text()) if self.path.exists() else dict(enabled=False, url='', since=0, sent={}, last_alert={})
        self.state = 'Disabled' if not self.cfg['enabled'] else 'Ready'
        self.last_handoff = None
        self.retry_at = 0

    def status(self):
        with self.lock:
            return dict(enabled=self.cfg['enabled'], configured=bool(self.cfg['url']),
                        state=self.state, last_handoff=self.last_handoff,
                        confirm_seconds=CONFIRM_SECONDS, zigbee_confirm_seconds=ZIGBEE_CONFIRM_SECONDS)

    def persist(self):
        temporary = self.path.with_suffix('.tmp')
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as stream:
            json.dump(self.cfg, stream)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(self.path)

    def configure(self, payload):
        if type(payload.get('enabled')) is not bool:
            raise ValueError('enabled must be a boolean')
        with self.lock:
            url = payload.get('url') or self.cfg['url']
            if payload['enabled'] or url:
                validate_url(url)
            since = self.cfg['since'] if self.cfg['enabled'] and self.cfg['url'] == url else time.time()
            self.cfg = self.cfg | dict(enabled=payload['enabled'], url=url, since=since)
            self.persist()
            self.state = 'Ready' if payload['enabled'] else 'Disabled'
            self.retry_at = 0
        return self.status()

    def send(self, payload):
        with self.lock:
            if not self.cfg['enabled']:
                raise ValueError('Save and enable notifications first')
            url = validate_url(self.cfg['url'])
        # Disable proxies and redirects so local event data stays at the configured HA.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
        request = urllib.request.Request(url, data=json.dumps(payload).encode(),
            headers={'Content-Type':'application/json'}, method='POST')
        with opener.open(request, timeout=5) as response:
            if not 200 <= response.status < 300:
                raise OSError('HA did not accept the notification event')
        with self.lock:
            self.last_handoff = time.time()
            self.state = 'Last event handed to HA; phone delivery handled by your automation'

    def test(self):
        self.send(dict(event='test', device_id='notification-test', name='Control4 Monitor',
                       incident_id=None, message='Test: Control4 controller alerts are configured for this phone.'))
        return self.status()

    def process(self):
        with self.lock:
            if not self.cfg['enabled']:
                return
        # Incidents appear here only after their SQLite evidence transaction commits.
        incidents = sorted(self.monitor.store.incidents(), key=lambda i: i['id'])
        with self.monitor.lock:
            devices = {d.id:d for d in self.monitor.devices if d.kind == 'controller'}
            states = {key:dict(value) for key,value in self.monitor.status.items()}
        now = time.time()
        for incident in incidents:
            key, device = str(incident['id']), devices.get(incident['device'])
            with self.lock:
                if (not self.cfg['enabled'] or key in self.cfg['sent'] or
                    incident['ts'] < self.cfg['since'] or not device or
                    incident['trigger'] not in ('network', 'zigbee')):
                    continue
                status = states.get(device.id, {})
                last_sample = status.get('last_sample')
                fresh = last_sample is not None and 0 <= now-last_sample <= max(30, self.monitor.cfg['interval_seconds']*3)
                zigbee = self.monitor.zigbee.status(device.id, now)
                radio_incident = incident['trigger'] == 'zigbee'
                recovered = (zigbee.get('last_success') is not None and
                             zigbee['last_success'] >= incident['ts']) if radio_incident else (
                             fresh and status.get('state') == 'healthy' and last_sample >= incident['ts'])
                if incident['recovered_at'] is not None or recovered:
                    self.cfg['sent'][key] = 'Suppressed: controller recovered or remained reachable'
                    self.persist()
                    continue
                # A log reader disconnect is not proof that its controller is offline.
                # Wait beyond probe debounce, and recheck fresh network observations.
                if radio_incident:
                    if zigbee['state'] != 'fault':
                        continue
                else:
                    offline_since = status.get('unreachable_since')
                    if (now-incident['ts'] < CONFIRM_SECONDS or not fresh or status.get('state') != 'unreachable' or
                        offline_since is None or now-offline_since < CONFIRM_SECONDS):
                        continue
                # A stream drop and failed probes can describe the same outage.
                alert_key = device.id + ':zigbee' if radio_incident else device.id
                previous = self.cfg['last_alert'].get(alert_key, 0)
                if 0 <= incident['ts'] - previous < 120:
                    self.cfg['sent'][key] = 'Grouped with recent controller alert'
                    self.persist()
                    continue
            summary = 'Zigbee faults have continued for at least two minutes' if radio_incident else 'controller offline confirmed'
            payload = dict(event='controller_incident_saved', device_id=device.id, name=device.name,
                incident_id=incident['id'], trigger=incident['trigger'], reason=incident['reason'],
                message=f'{device.name}: {summary}. Incident #{incident["id"]} saved with up to {self.monitor.cfg["retention_minutes"]} minutes of available logs and checks. Capture continues after recovery.')
            self.send(payload)
            with self.lock:
                self.cfg['sent'][key] = 'Handed to HA'
                self.cfg['last_alert'][alert_key] = incident['ts']
                keep = {str(i['id']) for i in incidents}
                self.cfg['sent'] = {k:v for k,v in self.cfg['sent'].items() if k in keep}
                self.persist()

    def worker(self):
        while not self.monitor.stop.wait(2):
            if time.monotonic() < self.retry_at:
                continue
            try:
                self.process()
            except Exception:
                # Do not include exception text: the URL contains a private webhook ID.
                with self.lock:
                    self.state = 'HA notification handoff failed; retrying in 30 seconds'
                self.retry_at = time.monotonic() + 30
