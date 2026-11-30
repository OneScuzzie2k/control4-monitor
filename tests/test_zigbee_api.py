import asyncio
import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'control4_monitor'/'app'))
from core import load_options
from main import Monitor
from zigbee import ZigbeeHealth
from zigbee_api import classify_server, match_controllers, AccessFailure, AuthorizationFailure, CertificateFailure, NETWORK_PATH, connection, get_json, MAX_RESPONSE


def running(server_id=101):
    return dict(id=server_id,name='Example controller',meshStatus=-1,zapEnabled=1,
        zapIsCoordinator=1,zserverUserStateEx='Running',zserverEnabledEx='Running',
        zapStatusEx='Running',foundRunningZserver=True,zserverChannel=14)


class LiveZigbeeTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.directory=Path(self.tmp.name)
        self.cfg,devices=load_options({'devices':[dict(name='Example',host='192.0.2.10')]})
        self.monitor=Monitor(self.cfg,devices,self.directory)
        self.device=devices[0]
        self.api=self.monitor.zigbee_api
        self.start=int(time.time())+1
        self.inventory=[dict(id=101,bindings=[dict(address=self.device.host)])]

    def tearDown(self):
        self.monitor.stop.set()
        self.monitor.store.close()
        self.tmp.cleanup()

    def connect(self):
        payload=dict(action='connect',director=self.device.id,email='example@example.invalid',
                     password='private password',consent=True)
        with patch('zigbee_api.common_name',return_value='control4_example'), \
             patch('zigbee_api.connection',return_value=(MagicMock(),'a'*64)), \
             patch('zigbee_api.authorize',new=AsyncMock(return_value=('private account token','private director token',self.start+10000))), \
             patch('zigbee_api.get_json',side_effect=[[running()],self.inventory]), \
             patch('zigbee_api.time.time',return_value=self.start):
            return self.api.configure(payload)

    def poll(self, row, offset):
        with patch('zigbee_api.get_json',side_effect=[[row],self.inventory]), \
             patch('zigbee_api.time.time',return_value=self.start+offset):
            self.api._poll()

    def test_disabled_and_running_rows_use_explicit_fields_not_unknown_mesh_status(self):
        self.assertEqual(classify_server(running()),'running')
        self.assertEqual(classify_server(dict(zapEnabled=0,zapIsCoordinator=0,zserverUserStateEx='Not Running')),'disabled')
        self.assertEqual(classify_server(running()|{'zapStatusEx':'Not Running'}),'failure')
        self.assertEqual(classify_server({'zapEnabled':1}),'unknown')
        self.assertEqual(classify_server(None),'unknown')

    def test_exact_ip_mapping_and_ambiguous_names_do_not_guess(self):
        devices=self.monitor.devices
        self.assertEqual(match_controllers(devices,self.inventory,{101}),{self.device.id:101})
        self.assertEqual(match_controllers(devices,[dict(id=101,name='Example')],{101}),{})
        self.assertEqual(match_controllers(devices,self.inventory+[dict(id=102,connections=[dict(address=self.device.host)])],{101,102}),{})

    def test_account_token_only_saved_and_never_in_status_or_evidence(self):
        status=self.connect()
        self.assertTrue(status['enabled'])
        self.assertEqual(status['mappings'],{self.device.id:101})
        saved=self.api.path.read_text()
        self.assertIn('private account token',saved)
        self.assertNotIn('private password',saved)
        self.assertNotIn('private director token',saved)
        exported=json.dumps([self.monitor.snapshot(),self.monitor.store.export()])
        self.assertNotIn('private account token',exported)
        self.assertNotIn('private director token',exported)

    def test_user_storage_consent_is_required_before_sign_in(self):
        with patch('zigbee_api.authorize') as auth:
            with self.assertRaises(ValueError):self.api.configure(dict(action='connect'))
            auth.assert_not_called()
        self.assertFalse(self.api.path.exists())

    def test_live_failure_preserves_hour_but_alert_waits_two_minutes(self):
        self.connect()
        self.monitor.notifications.configure(dict(enabled=True,url='http://192.0.2.40:8123/api/webhook/example_local_webhook_id'))
        self.monitor.store.add(self.device.id,'device_log',{'message':'prior radio evidence'},self.start-3500)
        failed=running()|dict(zapStatusEx='Not Running')
        with patch.object(self.monitor.notifications,'send') as send:
            for offset in (10,40,70,100):
                self.poll(failed,offset)
                with patch('notifications.time.time',return_value=self.start+offset):self.monitor.notifications.process()
            send.assert_not_called()
            self.poll(failed,130)
            with patch('notifications.time.time',return_value=self.start+130):self.monitor.notifications.process()
            send.assert_called_once()
            self.assertIn('Zigbee',send.call_args.args[0]['message'])
        incident=self.monitor.store.incidents()[0]
        self.assertTrue(any(r['payload'].get('message')=='prior radio evidence' for r in self.monitor.store.export(incident['id'])['records']))
        self.poll(running(),160)
        self.assertIsNotNone(self.monitor.store.incidents()[0]['recovered_at'])

    def test_short_drop_disabled_and_stale_readings_never_become_prolonged(self):
        self.connect()
        self.poll(running()|dict(zapStatusEx='Not Running'),10)
        self.assertEqual(self.monitor.zigbee.status(self.device.id,self.start+20)['state'],'brief_fault')
        self.poll(running(),40)
        self.assertEqual(self.monitor.zigbee.status(self.device.id,self.start+40)['state'],'working')
        self.assertEqual(self.monitor.zigbee.status(self.device.id,self.start+116)['state'],'unknown')
        disabled=dict(id=101,zapEnabled=0,zapIsCoordinator=0,zserverUserStateEx='Not Running')
        self.poll(disabled,140)
        self.assertEqual(self.monitor.zigbee.status(self.device.id,self.start+140)['state'],'disabled')

    def test_api_unknown_breaks_failure_confirmation_and_running_does_not_erase_radio_fault(self):
        from test_zigbee import message,FAIL
        health=ZigbeeHealth()
        health.set_live('one','failure',self.start)
        health.set_live('one','unknown',self.start+60)
        health.set_live('one','failure',self.start+120)
        self.assertEqual(health.status('one',self.start+120)['state'],'brief_fault')
        health.observe('two',message(self.start,FAIL),self.start)
        health.set_live('two','running',self.start+10)
        self.assertEqual(health.status('two',self.start+10)['state'],'brief_fault')
        self.assertIsNone(health.status('two',self.start+10)['last_success'])

    def test_restart_renews_with_saved_token_and_disconnect_forgets_access(self):
        self.connect()
        restarted=type(self.api)(self.monitor,self.directory)
        with patch('zigbee_api.authorize',new=AsyncMock(return_value=('private account token','new token',self.start+1000))) as auth, \
             patch('zigbee_api.get_json',side_effect=[[running()],self.inventory]):
            restarted._poll()
            self.assertEqual(auth.call_args.args,('control4_example','private account token'))
        restarted.configure({'action':'disconnect'})
        self.assertNotIn('private account token',restarted.path.read_text())
        self.assertIsNone(restarted.token)

    def test_invalid_director_mapping_and_duplicate_server_ids_rejected(self):
        self.connect()
        with self.assertRaises(ValueError):self.api.configure(dict(action='map',mappings={self.device.id:999}))
        for rows in ({},[running(),running()], [{'id':True}]):
            with self.assertRaises(AccessFailure):self.api.validate_rows(rows)

    def test_certificate_change_is_rejected_before_any_bearer_is_sent(self):
        client=MagicMock()
        client.sock.getpeercert.return_value=b'changed certificate'
        with patch('zigbee_api.http.client.HTTPSConnection',return_value=client):
            with self.assertRaises(AccessFailure):connection('192.0.2.10','a'*64)
        client.request.assert_not_called()
        client.close.assert_called_once()

    def test_diagnostic_transport_is_get_only_bounded_and_does_not_follow_redirects(self):
        client=MagicMock()
        response=client.getresponse.return_value
        with patch('zigbee_api.connection',return_value=(client,'a'*64)) as connect:
            with self.assertRaises(ValueError):get_json('192.0.2.10','a'*64,'private token','/api/v1/commands')
            connect.assert_not_called()
            for code,body in [(302,b''),(403,b''),(200,b'x'*(MAX_RESPONSE+1))]:
                response.status=code
                response.read.return_value=body
                with self.assertRaises(AccessFailure) as error:get_json('192.0.2.10','a'*64,'private token','/api/v1/zigbee')
                self.assertNotIn('private token',str(error.exception))
            self.assertTrue(all(call.args[0]=='GET' for call in client.request.call_args_list))

    def test_transient_poll_error_keeps_token_and_original_timestamp_until_stale(self):
        import http.client
        self.connect()
        token=self.api.token
        with patch('zigbee_api.time.time',return_value=self.start+30):
            self.assertEqual(self.api.poll_failed(http.client.RemoteDisconnected('private token')),30)
        self.assertEqual(self.api.token,token)
        status=self.monitor.zigbee.status(self.device.id,self.start+40)
        self.assertEqual(status['state'],'working')
        self.assertEqual(status['checked_at'],self.start)
        self.assertEqual(self.monitor.zigbee.status(self.device.id,self.start+76)['state'],'unknown')
        self.assertNotIn('private token',json.dumps(self.api.status()))
        self.assertEqual(self.monitor.store.incidents(),[])
        self.poll(running(),80)
        self.assertIsNone(self.api.last_error)
        self.assertEqual(self.monitor.zigbee.status(self.device.id,self.start+80)['state'],'working')

    def test_only_authorization_failure_invalidates_token_and_bad_certificate_is_unknown(self):
        self.connect()
        self.api.poll_failed(AuthorizationFailure('expired'))
        self.assertIsNone(self.api.token)
        self.assertEqual(self.api.poll_failed(CertificateFailure('changed')),300)
        self.assertEqual(self.monitor.zigbee.status(self.device.id)['state'],'unknown')

    def test_manual_mapping_survives_restart_when_inventory_cannot_be_read(self):
        self.connect()
        with patch('zigbee_api.get_json',side_effect=[[running()],OSError('inventory unavailable')]):
            self.api.configure(dict(action='map',mappings={self.device.id:101}))
        restarted=type(self.api)(self.monitor,self.directory)
        with patch('zigbee_api.authorize',new=AsyncMock(return_value=('private account token','new token',self.start+1000))), \
             patch('zigbee_api.get_json',side_effect=[[running()],OSError('inventory unavailable')]):
            restarted._poll()
        self.assertEqual(restarted.mapping,{self.device.id:101})
