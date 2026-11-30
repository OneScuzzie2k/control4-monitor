import json
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch, MagicMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'control4_monitor' / 'app'))
from core import load_options
from main import Monitor
from control4logs import event_reason, failure_reason, open_connection, query_loggers, PATHS


class Control4LogTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.cfg, devices = load_options({'devices': [dict(name='Example', host='192.0.2.10')]})
        self.device_id = devices[0].id
        self.monitor = Monitor(self.cfg, devices, self.path)
        self.reader = self.monitor.control4_logs

    def tearDown(self):
        self.monitor.stop.set()
        self.monitor.store.close()
        self.tmp.cleanup()

    def test_stale_tails_do_not_trigger_new_incidents(self):
        now = time.time()
        old = b'2020-01-01T00:00:00+00:00 host err Ethernet failed'
        self.reader.record(self.device_id, PATHS[0], old, True)
        self.assertEqual(len(self.monitor.store.records()), 1)
        self.assertEqual(self.monitor.store.incidents(), [])
        self.assertIsNone(event_reason('ERROR: no timestamp', now))

    def test_radio_faults_group_and_explicit_success_recovers_saved_evidence(self):
        from test_zigbee import message, FAIL, GOOD
        now=int(time.time())
        self.monitor.store.add(self.device_id, 'probe', {'state':'healthy'}, now-3500)
        for offset in (0,30,60,90,120):
            with patch('control4logs.time.time',return_value=now+offset):
                self.reader.record(self.device_id, PATHS[0], message(now+offset,FAIL).encode())
        incidents=self.monitor.store.incidents()
        self.assertEqual(len(incidents),1)
        self.assertEqual(incidents[0]['trigger'],'zigbee')
        self.assertIsNone(incidents[0]['recovered_at'])
        with patch('control4logs.time.time',return_value=now+130):
            self.reader.record(self.device_id, PATHS[0], message(now+130,GOOD).encode())
        self.assertEqual(self.monitor.store.incidents()[0]['recovered_at'],now+130)
        self.assertTrue(any(r['kind']=='probe' for r in self.monitor.store.export(incidents[0]['id'])['records']))

    def test_routine_error_messages_do_not_fill_incident_history(self):
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        self.assertIsNone(event_reason(stamp+' host err dhclient suspect value in option - discarded',time.time()))
        self.assertIsNone(event_reason(stamp+' host err audio: ERROR: Invalid processor or output handle',time.time()))
        self.assertIn('Zigbee',event_reason(stamp+' host ERROR: ZapClient::tick: response timed out',time.time()))
        self.assertIn('critical',event_reason(stamp+' host err kernel panic',time.time()))

    def test_disconnect_reason_is_useful_without_raw_exception_details(self):
        self.assertEqual(failure_reason(ConnectionResetError('private peer details')),'connection_reset')
        self.assertEqual(failure_reason(OSError('Stream closed')),'stream_closed_by_peer')
        self.assertNotIn('private',failure_reason(RuntimeError('private message')))

    def test_live_link_event_preserves_prior_evidence(self):
        self.monitor.store.add(self.device_id, 'probe', {'state':'healthy'})
        stamp = datetime.now(timezone.utc).isoformat(timespec='seconds')
        line = (stamp + ' host info IPv6: ADDRCONF(NETDEV_UP): eth0: link is not ready').encode()
        self.reader.record(self.device_id, PATHS[3], line)
        incident = self.monitor.store.incidents()[0]
        self.assertEqual(incident['trigger'], 'device_log')
        self.assertIn('Ethernet', incident['reason'])
        self.assertEqual(len(self.monitor.store.export(incident['id'])['records']), 2)

    def test_replayed_tail_deduplicated_but_live_repeated_lines_kept(self):
        self.reader.record(self.device_id, PATHS[0], b'example line', True)
        self.reader.record(self.device_id, PATHS[0], b'example line', True)
        self.assertEqual(len(self.monitor.store.records()), 1)
        self.reader.record(self.device_id, PATHS[0], b'example line', False)
        self.assertEqual(len(self.monitor.store.records()), 2)

    def test_certificate_mismatch_closes_before_command(self):
        raw, connection, context = MagicMock(), MagicMock(), MagicMock()
        connection.getpeercert.return_value = b'unexpected certificate'
        context.wrap_socket.return_value = connection
        with patch('control4logs.socket.create_connection', return_value=raw), patch('control4logs.ssl.SSLContext', return_value=context):
            with self.assertRaisesRegex(ValueError, 'certificate changed'):
                open_connection('192.0.2.10', '0' * 64)
        connection.sendall.assert_not_called()
        connection.close.assert_called_once()

    def test_connection_verified_and_persisted_without_accounts(self):
        connection = MagicMock()
        connection.recv.return_value = b'Logger Type Destination\nzap program /var/log/debug/zap.log\nOK\n'
        with patch('control4logs.open_connection', return_value=(connection, 'a'*64)):
            self.reader.configure(dict(device=self.device_id, action='connect'))
        connection.sendall.assert_called_once_with(b'log\n')
        saved = json.loads(self.reader.path.read_text())
        self.assertEqual(saved[self.device_id], {'pin':'a'*64})
        restarted = type(self.reader)(self.monitor, self.path)
        self.assertTrue(restarted.status(self.device_id)['enabled'])
        self.reader.configure(dict(device=self.device_id, action='disconnect'))
        self.assertFalse(self.reader.status(self.device_id)['enabled'])

    def test_incompatible_service_is_not_saved(self):
        connection = MagicMock()
        connection.recv.return_value = b'ERROR\n'
        with patch('control4logs.open_connection', return_value=(connection, 'a'*64)):
            # Bound the synthetic peer to one response, then EOF.
            connection.recv.side_effect = [b'ERROR\n', b'']
            with self.assertRaises(ValueError):
                self.reader.configure(dict(device=self.device_id, action='connect'))
        self.assertFalse(self.reader.path.exists())

    def test_heartbeat_is_discarded_and_stream_shutdown_closes_socket(self):
        connection = MagicMock()
        line = b'2020-01-01T00:00:00+00:00 host info existing log\n'
        def receive(*args):
            self.monitor.stop.set()
            return b'\x00\x00' + line
        connection.recv.side_effect = receive
        self.reader.connections[self.device_id] = {'pin':'a'*64}
        with patch('control4logs.open_connection', return_value=(connection, 'a'*64)):
            self.reader.stream(self.device_id, PATHS[0], 0)
        connection.sendall.assert_called_once_with(('tail '+PATHS[0]+'\n').encode())
        self.assertEqual(self.monitor.store.records()[0]['payload']['message'], line.decode().strip())
        connection.close.assert_called_once()

    def test_established_stream_loss_preserves_hour_and_survives_cleanup_restart(self):
        now = time.time()
        self.monitor.store.add(self.device_id, 'device_log', {'message':'prior controller evidence'}, now-3590)
        connection = MagicMock()
        connection.recv.side_effect = [b'2020-01-01T00:00:00+00:00 host info tail\n', b'']
        self.reader.connections[self.device_id] = {'pin':'a'*64}
        with patch('control4logs.open_connection', return_value=(connection, 'a'*64)), patch.object(self.monitor.stop, 'wait', return_value=True):
            self.reader.stream(self.device_id, PATHS[0], 0)
        incident = self.monitor.store.incidents()[0]
        self.assertEqual(incident['trigger'], 'management')
        self.monitor.store.prune(now+7200)
        self.assertEqual(self.monitor.store.records(), [])
        self.monitor.store.close()
        self.monitor = Monitor(self.cfg, self.monitor.devices, self.path)
        preserved = self.monitor.store.export(incident['id'])
        self.assertTrue(any(r['payload'].get('message')=='prior controller evidence' for r in preserved['records']))
        # Recovery after a lengthy outage starts a new capture window.
        self.monitor.store.recover(self.device_id, now+7200, trigger='management')
        self.monitor.store.add(self.device_id, 'device_log', {'message':'after reconnection'}, now+7201)
        self.assertTrue(any(r['payload'].get('message')=='after reconnection' for r in self.monitor.store.export(incident['id'])['records']))

    def test_missing_initial_log_does_not_create_false_offline_incident(self):
        connection = MagicMock()
        connection.recv.return_value = b'ERROR\n'
        self.reader.connections[self.device_id] = {'pin':'a'*64}
        with patch('control4logs.open_connection', return_value=(connection, 'a'*64)), patch.object(self.monitor.stop, 'wait', return_value=True):
            self.reader.stream(self.device_id, PATHS[0], 0)
        self.assertEqual(self.monitor.store.incidents(), [])

    def test_multiple_failed_streams_group_until_failed_streams_recover(self):
        self.reader.stream_failed(self.device_id, PATHS[0])
        self.reader.stream_failed(self.device_id, PATHS[1])
        self.reader.stream_failed(self.device_id, PATHS[0])
        self.assertEqual(len(self.monitor.store.incidents()), 1)
        self.reader.stream_recovered(self.device_id, PATHS[0])
        self.assertIsNone(self.monitor.store.incidents()[0]['recovered_at'])
        self.reader.stream_recovered(self.device_id, PATHS[1])
        self.assertIsNotNone(self.monitor.store.incidents()[0]['recovered_at'])
