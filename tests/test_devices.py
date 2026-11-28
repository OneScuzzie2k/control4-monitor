import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'control4_monitor' / 'app'))
from core import load_options
from discovery import parse_response
from main import Monitor

EXAMPLE = dict(name='Example controller', host='192.0.2.10', kind='controller', tcp_ports='443', ping=True)


class DeviceManagementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name)
        self.cfg, self.devices = load_options({'devices': [EXAMPLE]})
        self.monitor = Monitor(self.cfg, self.devices, self.path)

    def tearDown(self):
        self.monitor.store.close()
        self.tmp.cleanup()

    async def test_ui_edits_persist_without_changing_evidence_or_advanced_settings(self):
        m = self.monitor
        original_id = self.devices[0].id
        m.store.add(original_id, 'syslog', {'message': 'prior evidence'})
        m.change_device('edit', {'id': original_id, 'device': EXAMPLE | {'name': 'Renamed controller'}})
        m.change_device('add', {'device': EXAMPLE | {'host': '192.0.2.20', 'name': 'Another controller'}})
        self.assertEqual(len(m.devices), 2)
        self.assertEqual(m.cfg['interval_seconds'], 10)
        m.store.close()
        self.monitor = Monitor(self.cfg, self.devices, self.path)
        self.assertEqual(self.monitor.devices[0].name, 'Renamed controller')
        self.assertEqual(len(self.monitor.devices), 2)
        self.monitor.change_device('remove', {'id': original_id})
        self.assertEqual(len(self.monitor.store.records(original_id)), 1)

    async def test_bad_device_never_overwrites_valid_configuration(self):
        m = self.monitor
        m.change_device('edit', {'id': self.devices[0].id, 'device': EXAMPLE})
        before = m.devices_path.read_bytes()
        with self.assertRaises(ValueError):
            m.change_device('add', {'device': EXAMPLE})
        with self.assertRaises(ValueError):
            m.change_device('edit', {'id': self.devices[0].id, 'device': EXAMPLE | {'host': 'invalid'}})
        self.assertEqual(m.devices_path.read_bytes(), before)
        self.assertEqual(len(m.devices), 1)

    async def test_edit_and_remove_while_probe_is_in_flight(self):
        m = self.monitor
        entered, release = asyncio.Event(), asyncio.Event()
        async def delayed(*args):
            entered.set()
            await release.wait()
            return {'ok': True, 'ms': 1}
        with patch('main.ping', side_effect=delayed), patch('main.tcp_probe', return_value={'ok': True, 'ms': 1}):
            task = asyncio.create_task(m.sample(m.devices[0]))
            await entered.wait()
            m.change_device('remove', {'id': m.devices[0].id})
            release.set()
            await task
        self.assertEqual(m.snapshot()['devices'], [])
        # Scheduled coroutine may also begin only after the target was removed.
        await m.sample(self.devices[0])


class DiscoveryTests(unittest.TestCase):
    def test_controller_and_touchscreen_metadata(self):
        packet = b'SDDP/1.0 200 OK\r\nHost: "Example"\r\nType: "c4:control4_ea1"\r\nModel: "C4-EA1"\r\n\r\n'
        result = parse_response(packet, '192.0.2.10')
        self.assertEqual(result['kind'], 'controller')
        self.assertEqual(result['host'], '192.0.2.10')
        result = parse_response(packet.replace(b'control4_ea1', b'uidevice_glassedge7_touchscreen'), '192.0.2.20')
        self.assertEqual(result['kind'], 'screen')

    def test_unrelated_malformed_and_public_announcements_are_ignored(self):
        self.assertIsNone(parse_response(b'invalid', '192.0.2.10'))
        self.assertIsNone(parse_response(b'SDDP/1.0 200 OK\r\nType: "Samsung:TV"\r\n', '192.0.2.10'))
        self.assertIsNone(parse_response(b'SDDP/1.0 200 OK\r\nType: "c4:control4_ea1"\r\n', '8.8.8.8'))
        self.assertIsNone(parse_response(b'x' * 20000, '192.0.2.10'))
