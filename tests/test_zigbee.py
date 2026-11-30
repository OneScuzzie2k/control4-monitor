import sys
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'control4_monitor' / 'app'))
from zigbee import ZigbeeHealth, log_signal


def message(stamp, body):
    return datetime.fromtimestamp(stamp, timezone.utc).isoformat() + ' host [123] ' + body


FAIL = 'ERROR: ZapServer::run: EZSP incurred a fatal condition: EZSP_ASH_NOT_CONNECTED'
GOOD = 'DEBUG: Message Sent: Type: EMBER_OUTGOING_DIRECT, Status: EMBER_SUCCESS, EUID: example'


class ZigbeeTests(unittest.TestCase):
    def setUp(self):
        self.health = ZigbeeHealth()
        self.start = int(time.time())

    def observe(self, offset, body=FAIL):
        stamp = self.start + offset
        return self.health.observe('controller', message(stamp, body), stamp)

    def status(self, offset):
        return self.health.status('controller', self.start + offset)

    def test_brief_drop_recovers_without_prolonged_fault(self):
        self.observe(0)
        self.assertEqual(self.status(15)['state'], 'brief_fault')
        self.observe(20, GOOD)
        self.assertEqual(self.status(21)['state'], 'working')
        self.assertIsNone(self.status(21)['fault_since'])
        self.assertEqual(self.status(321)['state'], 'unknown')

    def test_repeated_fresh_failures_required_for_prolonged_fault(self):
        for offset in (0, 30, 60, 90):
            self.observe(offset)
        self.assertEqual(self.status(119)['state'], 'brief_fault')
        self.observe(120)
        self.assertEqual(self.status(121)['state'], 'fault')
        self.assertEqual(self.status(211)['state'], 'unknown')
        self.assertIn('recovery', self.status(211)['description'])

    def test_silence_does_not_prove_prolonged_failure_or_recovery(self):
        self.observe(0)
        self.assertEqual(self.status(121)['state'], 'unknown')
        self.observe(180)
        self.assertEqual(self.status(181)['state'], 'brief_fault')
        self.assertEqual(self.status(181)['fault_since'], self.start+180)

    def test_old_replayed_or_out_of_order_logs_cannot_change_health(self):
        self.assertIsNone(self.health.observe('controller', message(self.start-600, GOOD), self.start))
        self.observe(10)
        self.assertIsNone(self.health.observe('controller', message(self.start, GOOD), self.start+10))
        self.assertIsNone(self.observe(10))
        self.assertEqual(self.status(11)['state'], 'brief_fault')

    def test_enabled_daemon_and_message_acceptance_do_not_prove_radio_health(self):
        for body in ('zap enabled', 'INFO: NCP accepted unicast, status: EMBER_SUCCESS',
                     'ERROR: Unable to ack inbound message', 'ERROR: Message Sent: Status: EMBER_SUCCESS'):
            self.assertIsNone(log_signal(message(self.start, body), self.start))
        self.assertEqual(self.status(0)['state'], 'unknown')

    def test_restart_and_devices_have_independent_observation_windows(self):
        self.observe(0)
        self.assertEqual(self.health.status('other', self.start)['state'], 'unknown')
        self.assertEqual(ZigbeeHealth().status('controller', self.start)['state'], 'unknown')
