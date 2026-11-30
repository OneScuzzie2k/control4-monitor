import json
from contextlib import closing
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'control4_monitor' / 'app'))
from core import load_options
from main import Monitor
from notifications import validate_url

URL='http://192.0.2.40:8123/api/webhook/example_local_webhook_id'


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)
        self.cfg, devices=load_options({'devices':[
            dict(name='Example controller',host='192.0.2.10'),
            dict(name='Example screen',host='192.0.2.20',kind='screen')]})
        self.monitor=Monitor(self.cfg,devices,self.path)
        self.controller,self.screen=devices
        self.notifications=self.monitor.notifications
        self.alert_time=time.time()+300
        self.monitor.status[self.controller.id].update(state='unreachable',last_sample=self.alert_time,
                                                     unreachable_since=self.alert_time-300)

    def tearDown(self):
        self.monitor.store.close()
        self.tmp.cleanup()

    def enable(self):
        self.notifications.configure(dict(enabled=True,url=URL))

    def process(self, notifications=None, at=None):
        with patch('notifications.time.time',return_value=at or self.alert_time):
            (notifications or self.notifications).process()

    def test_only_local_ha_webhook_urls_allowed(self):
        self.assertEqual(validate_url(URL),URL)
        for value in ['https://example.com/api/webhook/long_enough_token',
                      'http://8.8.8.8/api/webhook/long_enough_token',
                      'http://192.0.2.40/other/path',
                      'http://name:password@192.0.2.40/api/webhook/long_enough_token',
                      URL+'?secret=x',URL+'#fragment',
                      'http://192.0.2.40/api/webhook/short']:
            with self.assertRaises(ValueError):validate_url(value)

    def test_alert_sent_only_after_incident_evidence_is_committed(self):
        self.enable()
        now=time.time()+1
        self.monitor.store.add(self.controller.id,'device_log',{'message':'private log text'},now-100)
        incident=self.monitor.store.incident(self.controller.id,'connection lost',now)
        received=[]
        def send(payload):
            # A separate SQLite connection sees only committed evidence.
            with closing(sqlite3.connect(self.path/'monitor.db')) as db:
                self.assertEqual(db.execute('SELECT count(*) FROM evidence WHERE incident=?',(incident,)).fetchone()[0],1)
            received.append(payload)
        with patch.object(self.notifications,'send',side_effect=send):
            self.process()
        self.assertEqual(len(received),1)
        self.assertEqual(received[0]['incident_id'],incident)
        self.assertIn('saved',received[0]['message'])
        self.assertNotIn('private log text',json.dumps(received[0]))

    def test_screens_old_manual_and_error_only_incidents_do_not_notify(self):
        now=time.time()
        self.monitor.store.incident(self.controller.id,'old outage',now-100)
        self.enable()
        for device,trigger in [(self.screen.id,'network'),(self.controller.id,'manual'),(self.controller.id,'device_log'),(self.controller.id,'syslog')]:
            self.monitor.store.incident(device,'other incident',now+1,trigger=trigger)
        with patch.object(self.notifications,'send') as send:
            self.process()
            send.assert_not_called()

    def test_same_outage_grouped_and_success_not_repeated_after_restart(self):
        self.enable()
        now=time.time()+1
        self.monitor.store.incident(self.controller.id,'stream lost',now,trigger='management')
        self.monitor.store.incident(self.controller.id,'offline',now+30,trigger='network')
        with patch.object(self.notifications,'send') as send:
            self.process()
            self.process()
            self.assertEqual(send.call_count,1)
        restarted=type(self.notifications)(self.monitor,self.path)
        with patch.object(restarted,'send') as send:
            self.process(restarted)
            send.assert_not_called()

    def test_failed_handoff_remains_pending_for_retry(self):
        self.enable()
        incident=self.monitor.store.incident(self.controller.id,'offline',time.time()+1)
        with patch.object(self.notifications,'send',side_effect=OSError('offline')):
            with self.assertRaises(OSError):self.process()
        self.assertNotIn(str(incident),self.notifications.cfg['sent'])
        with patch.object(self.notifications,'send') as send:
            self.process()
            send.assert_called_once()

    def test_webhook_secret_excluded_from_status_and_evidence_exports(self):
        self.enable()
        self.assertNotIn('example_local_webhook_id',json.dumps([self.notifications.status(),self.monitor.snapshot(),self.monitor.store.export()]))
        self.assertIn('example_local_webhook_id',self.notifications.path.read_text())

    def test_log_stream_loss_with_healthy_network_is_saved_without_phone_alert(self):
        self.enable()
        self.monitor.status[self.controller.id].update(state='healthy')
        incident=self.monitor.store.incident(self.controller.id,'stream lost',time.time()+1,trigger='management')
        with patch.object(self.notifications,'send') as send:
            self.process()
            send.assert_not_called()
        self.assertEqual(self.monitor.store.export(incident)['metadata']['trigger'],'management')

    def test_short_network_outage_recovery_is_not_notified(self):
        self.enable()
        now=time.time()+1
        incident=self.monitor.store.incident(self.controller.id,'offline',now)
        self.monitor.store.recover(self.controller.id,now+20)
        self.monitor.status[self.controller.id].update(state='healthy')
        with patch.object(self.notifications,'send') as send:
            self.process()
            send.assert_not_called()
        self.assertIsNotNone(self.monitor.store.export(incident)['metadata']['recovered_at'])

    def test_sustained_fresh_unreachable_checks_required_before_alert(self):
        self.enable()
        start=time.time()+1
        self.monitor.store.incident(self.controller.id,'offline',start)
        with patch.object(self.notifications,'send') as send:
            self.monitor.status[self.controller.id].update(unreachable_since=start,last_sample=start+59)
            self.process(at=start+59)
            send.assert_not_called()
            self.monitor.status[self.controller.id]['last_sample']=start+61
            self.process(at=start+61)
            send.assert_called_once()

    def test_stale_checks_or_partial_service_failure_cannot_claim_offline(self):
        self.enable()
        self.monitor.store.incident(self.controller.id,'connection failure',time.time()+1)
        with patch.object(self.notifications,'send') as send:
            self.monitor.status[self.controller.id]['last_sample']=self.alert_time-100
            self.process()
            self.monitor.status[self.controller.id].update(state='degraded',last_sample=self.alert_time)
            self.process()
            send.assert_not_called()
            # Later total failure must be confirmed for a full minute of its own.
            self.monitor.status[self.controller.id].update(state='unreachable',unreachable_since=self.alert_time-10)
            self.process()
            send.assert_not_called()
            self.monitor.status[self.controller.id].update(last_sample=self.alert_time+60)
            self.process(at=self.alert_time+60)
            send.assert_called_once()

    def test_zigbee_alert_requires_repeated_two_minute_fault_and_saves_evidence(self):
        from test_zigbee import message, FAIL
        self.enable()
        start=int(time.time())+1
        self.monitor.status[self.controller.id]['state']='healthy'
        self.monitor.store.add(self.controller.id, 'device_log', {'message':'radio evidence'}, start-10)
        incident=self.monitor.store.incident(self.controller.id, 'radio fault', start, trigger='zigbee')
        with patch.object(self.notifications,'send') as send:
            for offset in (0,30,60,90):
                self.monitor.zigbee.observe(self.controller.id,message(start+offset,FAIL),start+offset)
            self.process(at=start+119)
            send.assert_not_called()
            self.monitor.zigbee.observe(self.controller.id,message(start+120,FAIL),start+120)
            self.process(at=start+120)
            send.assert_called_once()
            payload=send.call_args.args[0]
            self.assertIn('Zigbee',payload['message'])
            self.assertNotIn('offline confirmed',payload['message'])
            self.assertEqual(payload['incident_id'],incident)
            self.assertTrue(self.monitor.store.export(incident)['records'])
            self.process(at=start+121)
            send.assert_called_once()

    def test_brief_or_quiet_zigbee_faults_do_not_notify(self):
        from test_zigbee import message, FAIL, GOOD
        self.enable()
        start=int(time.time())+1
        self.monitor.store.incident(self.controller.id,'radio fault',start,trigger='zigbee')
        self.monitor.zigbee.observe(self.controller.id,message(start,FAIL),start)
        with patch.object(self.notifications,'send') as send:
            self.process(at=start+300)
            send.assert_not_called()
            self.monitor.zigbee.observe(self.controller.id,message(start+301,GOOD),start+301)
            self.process(at=start+302)
            send.assert_not_called()
