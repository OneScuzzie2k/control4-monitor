"""Conservative Zigbee health inferred from timestamped native radio logs."""
from datetime import datetime
import re
import threading
import time

CONFIRM_SECONDS = 120
FAULT_FRESH_SECONDS = 90
SUCCESS_FRESH_SECONDS = 300


def log_signal(message, now):
    match = re.match(r'(\d{4}-\d\d-\d\d)[ T](\d\d:\d\d:\d\d(?:\.\d+)?)(?:\s*(\+\d\d:?\d\d|Z))?', message)
    if not match:
        return None
    try:
        stamp = datetime.fromisoformat(match[1] + 'T' + match[2] +
            (match[3] or '+00:00').replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None
    if not 0 <= now - stamp <= 120:
        return None  # Old reconnect tails must not create new health observations.
    if re.search(r'(?i)\bERROR:.*(?:EZSP_ASH_|NCP_FATAL|ZapClient.*(?:Timeout|timed out)|need to init|ZapServer.*fatal)', message):
        return 'failure', stamp
    if not re.search(r'(?i)\b(?:ERROR|FATAL):', message) and re.search(
            r'(?i)Message Sent:.*Status:\s*EMBER_SUCCESS\b|Sending reply for inbound message', message):
        return 'success', stamp
    return None


class ZigbeeHealth:
    def __init__(self):
        self.lock = threading.RLock()
        self.observations = {}
        self.live = {}

    def clear_live(self):
        with self.lock:
            self.live.clear()

    def set_live(self, device, state, stamp, **details):
        with self.lock:
            previous = self.live.get(device, {})
            since = previous.get('fault_since') if (state == 'failure' and
                previous.get('state') == 'failure' and 0 <= stamp-previous.get('checked_at',0) <= 75) else None
            self.live[device] = dict(details, state=state, checked_at=stamp,
                                    fault_since=(since if since is not None else stamp) if state == 'failure' else None)

    def observe(self, device, message, now=None):
        signal = log_signal(message, time.time() if now is None else now)
        if signal is None:
            return None
        kind, stamp = signal
        with self.lock:
            value = self.observations.setdefault(device, {})
            latest = max(value.get('last_fault', 0), value.get('last_success', 0))
            if stamp <= latest:
                return None  # Paths can replay or arrive out of order.
            if kind == 'success':
                value.update(last_success=stamp, fault_since=None)
            else:
                previous = value.get('last_fault')
                if (value.get('fault_since') is None or previous is None or
                        stamp - previous > FAULT_FRESH_SECONDS):
                    value['fault_since'] = stamp
                value['last_fault'] = stamp
            return kind, stamp

    def _log_status(self, device, now=None):
        now = time.time() if now is None else now
        with self.lock:
            value = dict(self.observations.get(device, {}))
        fault, success, since = value.get('last_fault'), value.get('last_success'), value.get('fault_since')
        state, description = 'unknown', 'No recent verified Zigbee activity'
        if since is not None and fault is not None:
            if 0 <= now - fault <= FAULT_FRESH_SECONDS:
                if fault - since >= CONFIRM_SECONDS:
                    state, description = 'fault', 'Repeated Zigbee faults for at least two minutes'
                else:
                    state, description = 'brief_fault', 'Fault observed; waiting to see whether it persists'
            else:
                description = 'Fault observed; recovery has not been verified'
        elif success is not None and 0 <= now - success <= SUCCESS_FRESH_SECONDS:
            state, description = 'working', 'Successful Zigbee activity observed within five minutes'
        return dict(value, state=state, description=description,
                    confirm_seconds=CONFIRM_SECONDS, last_success=success, last_fault=fault,
                    fault_since=since)

    def status(self, device, now=None):
        now = time.time() if now is None else now
        logs = self._log_status(device, now)
        with self.lock:
            live = dict(self.live.get(device, {}))
        if not live:
            return logs
        base = dict(logs, source='control4_api', checked_at=live['checked_at'],
                    director_id=live.get('director_id'), channel=live.get('channel'))
        if not 0 <= now-live['checked_at'] <= 75 or live['state'] == 'unknown':
            return base | dict(state='unknown', description='Live Zigbee query unavailable or controller not mapped', fault_since=None)
        if live['state'] == 'disabled':
            return base | dict(state='disabled', description='Zigbee is disabled in the Control4 configuration', fault_since=None)
        if live['state'] == 'failure':
            prolonged = live['checked_at'] - live['fault_since'] >= CONFIRM_SECONDS
            return base | dict(state='fault' if prolonged else 'brief_fault',
                description='Live queries report stopped Zigbee services' + (' for at least two minutes' if prolonged else '; waiting to see whether it persists'),
                fault_since=live['fault_since'], last_fault=live['checked_at'])
        if live['state'] == 'running':
            # Running daemons must not erase a fresh physical-radio transport error.
            if logs['state'] in ('brief_fault','fault'):
                return base | dict(description=logs['description'] + '; live services report Running')
            description = 'Live query: Zigbee server and access point report Running'
            if logs.get('last_fault',0) and logs.get('last_fault',0) > (logs.get('last_success') or 0):
                description += '; earlier radio fault recovery is unverified'
            return base | dict(state='working', description=description, fault_since=None,
                               last_success=live['checked_at'])
        return base | dict(state='unknown', description='Unrecognized live Zigbee status')
