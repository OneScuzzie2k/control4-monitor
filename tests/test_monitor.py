"""Behavioural tests using temporary local data and synthetic targets only."""
import asyncio
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "control4_monitor" / "app"))
from core import Device, Health, Store, load_options
from main import Monitor, make_handler, ping, tcp_probe, ThreadingHTTPServer


def sample(ping_ok, tcp_ok=None):
    return {"ping": {"ok": ping_ok}, "tcp": {} if tcp_ok is None else {"443": {"ok": tcp_ok}}}


class ConfigTests(unittest.TestCase):
    def test_empty_configuration_can_start(self):
        cfg, devices = load_options({})
        self.assertEqual(devices, [])
        self.assertEqual(cfg["retention_minutes"], 60)

    def test_ip_ports_and_duplicate_validation(self):
        item = dict(name="Test controller", host="192.0.2.10", kind="controller", tcp_ports="443, 80,443", ping=True)
        _, devices = load_options({"devices": [item]})
        self.assertEqual(devices[0].ports, (80, 443))
        for bad in ("-c 50", "example.com", "0.0.0.0", "127.0.0.1", "224.0.0.1"):
            with self.assertRaises(ValueError):
                load_options({"devices": [item | {"host": bad}]})
        with self.assertRaises(ValueError):
            load_options({"devices": [item, item]})
        with self.assertRaises(ValueError):
            load_options({"devices": [item | {"tcp_ports": "65536"}]})
        with self.assertRaises(ValueError):
            load_options({"devices": [item | {"tcp_ports": "", "ping": False}]})


class HealthTests(unittest.TestCase):
    def test_debounce_failure_and_recovery(self):
        h = Health(3, 2)
        h.update(sample(True)); h.update(sample(True))
        self.assertEqual(h.state, "healthy")
        h.update(sample(False)); h.update(sample(False))
        self.assertEqual(h.state, "healthy")
        self.assertEqual(h.update(sample(False)), ("healthy", "unreachable"))
        h.update(sample(True))
        self.assertEqual(h.state, "unreachable")
        self.assertEqual(h.update(sample(True)), ("unreachable", "healthy"))

    def test_open_tcp_does_not_hide_failed_echo_or_service(self):
        h = Health(1, 1)
        self.assertEqual(h.update(sample(True, False))[1], "degraded")
        self.assertEqual(h.update(sample(False, True))[1], "degraded")
        self.assertEqual(h.update(sample(False, False))[1], "unreachable")


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cfg, _ = load_options({"max_incidents": 2})
        self.path = Path(self.temp.name) / "test.db"
        self.store = Store(self.path, self.cfg)

    def tearDown(self):
        self.store.close()
        self.temp.cleanup()

    def test_incident_preserves_prior_hour_and_other_devices(self):
        now = time.time()
        self.store.add("a", "probe", {"old": True}, now - 3700)
        self.store.add("a", "syslog", {"message": "before"}, now - 3500)
        self.store.add("b", "probe", {"ok": True}, now - 2)
        incident = self.store.incident("a", "lost", now)
        self.store.add("a", "probe", {"after": True}, now + 1)
        self.store.prune(now + 4000)
        self.assertEqual(self.store.records(), [])
        records = self.store.export(incident)["records"]
        self.assertEqual(len(records), 3)
        self.assertIn("b", [r["device"] for r in records])
        self.assertFalse(any(r["payload"].get("old") for r in records))

    def test_clear_preserves_buffer_new_incidents_and_unique_ids_after_restart(self):
        self.store.add('a', 'syslog', {'message': 'keep rolling logs'})
        first = self.store.incident('a', 'old capture', manual=True)
        newer = self.store.incident('b', 'arrived during confirmation', manual=True)
        self.assertEqual(self.store.clear_incidents([first]), 1)
        self.assertEqual([i['id'] for i in self.store.incidents()], [newer])
        with self.assertRaises(KeyError):
            self.store.export(first)
        self.assertEqual(self.store.db.execute('SELECT COUNT(*) FROM evidence WHERE incident=?', (first,)).fetchone()[0], 0)
        self.store.clear_incidents([newer])
        self.store.close()
        self.store = Store(self.path, self.cfg)
        self.assertEqual(len(self.store.records()), 1)
        self.assertGreater(self.store.incident('a', 'new capture'), newer)
        for invalid in (None, [], [True], [-1], ['1']):
            with self.assertRaises(ValueError):
                self.store.clear_incidents(invalid)

    def test_long_outage_recovery_adds_fresh_capture(self):
        now = time.time()
        incident = self.store.incident("a", "lost", now)
        self.store.add("a", "probe", {"recovery": True}, now + 4000)
        self.store.recover("a", now + 4001)
        self.store.add("b", "syslog", {"message": "post recovery"}, now + 4002)
        export = self.store.export(incident)
        self.assertEqual(len(export["records"]), 2)
        self.assertEqual(export["metadata"]["recovered_at"], now + 4001)

    def test_incident_limit_and_deduplication_across_restart(self):
        now = time.time()
        first = self.store.incident("a", "lost", now)
        self.store.close()
        self.store = Store(self.path, self.cfg)
        self.assertEqual(first, self.store.incident("a", "still lost", now + 1))
        self.store.recover("a", now + 2)
        self.store.incident("b", "lost", now + 3)
        self.store.incident("c", "lost", now + 4)
        self.assertEqual(len(self.store.incidents()), 2)
        with self.assertRaises(KeyError):
            self.store.export(first)

    def test_byte_limits_mark_truncated_and_keep_newest(self):
        self.store.cfg = self.cfg | {"max_buffer_mb": 0.01}
        now = time.time()
        for n in range(20):
            self.store.add("a", "syslog", {"message": "x" * 1000, "n": n}, now + n)
        incident = self.store.incident("a", "lost", now + 20)
        self.store.prune(now + 20)
        self.assertLess(len(self.store.records()), 20)
        self.assertTrue(self.store.export(incident)["metadata"]["truncated"])
        self.assertEqual(self.store.records()[0]["payload"]["n"], 19)


class RuntimeTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_tcp_open_and_closed(self):
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        self.assertTrue((await tcp_probe("127.0.0.1", port, 1))["ok"])
        server.close(); await server.wait_closed()
        self.assertFalse((await tcp_probe("127.0.0.1", port, 1))["ok"])

    @unittest.skipIf(os.name == "nt", "Container uses Linux iputils")
    async def test_linux_ping(self):
        self.assertTrue((await ping("127.0.0.1", 1))["ok"])

    async def test_outage_capture_and_recovery_through_monitor(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, devices = load_options({"failure_threshold": 1, "recovery_threshold": 1,
                "devices": [dict(name="Test", host="192.0.2.10", kind="controller", tcp_ports="", ping=True)]})
            m = Monitor(cfg, devices, Path(tmp))
            try:
                with patch("main.ping", return_value={"ok": False, "error": "timeout"}):
                    await m.sample(devices[0])
                self.assertEqual(len(m.store.incidents()), 1)
                with patch("main.ping", return_value={"ok": True, "ms": 1}):
                    await m.sample(devices[0])
                self.assertIsNotNone(m.store.incidents()[0]["recovered_at"])
                self.assertEqual(m.snapshot()["devices"][0]["zigbee_status"], "not_measured")
            finally:
                m.store.close()


class WebTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        cfg, devices = load_options({})
        self.m = Monitor(cfg, devices, Path(self.temp.name))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(self.m, False))
        self.worker = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.worker.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown(); self.server.server_close(); self.worker.join()
        self.m.store.close(); self.temp.cleanup()

    def test_dashboard_api_and_evidence_download(self):
        with urllib.request.urlopen(self.url) as r:
            self.assertIn(b"Control4 Monitor", r.read())
            self.assertIn("script-src 'self'", r.headers['Content-Security-Policy'])
        with urllib.request.urlopen(self.url + "/ui.js") as r:
            self.assertIn(b"editDevice", r.read())
        self.m.store.add("test", "syslog", {"message": "<script>untrusted</script>"})
        with urllib.request.urlopen(self.url + "/api/export") as r:
            data = json.load(r)
            self.assertIn("attachment", r.headers["Content-Disposition"])
            self.assertEqual(data["records"][0]["payload"]["message"], "<script>untrusted</script>")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(self.url + "/api/export?incident=bad")
        self.assertEqual(error.exception.code, 404)

    def test_clear_api_requires_confirmation_and_request_header(self):
        incident = self.m.store.incident('test', 'synthetic capture')
        for headers, payload, expected in (
                ({}, {'confirm': True, 'ids': [incident]}, 403),
                ({'X-Control4-Monitor': '1'}, {'ids': [incident]}, 400)):
            req = urllib.request.Request(self.url + '/api/incidents/clear',
                data=json.dumps(payload).encode(), headers=headers)
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req)
            self.assertEqual(error.exception.code, expected)
            self.assertEqual(len(self.m.store.incidents()), 1)
        req = urllib.request.Request(self.url + '/api/incidents/clear',
            data=json.dumps({'confirm': True, 'ids': [incident]}).encode(),
            headers={'X-Control4-Monitor': '1'})
        with urllib.request.urlopen(req) as response:
            self.assertEqual(json.load(response), {'cleared': 1})
        self.assertEqual(self.m.store.incidents(), [])

    def test_ingress_rejects_direct_connections_even_with_spoofed_header(self):
        self.server.RequestHandlerClass = make_handler(self.m, True)
        req = urllib.request.Request(self.url + "/api/status", headers={"X-Ingress-Path": "/fake"})
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req)
        self.assertEqual(error.exception.code, 403)

    def test_manual_capture_requires_header_and_does_not_close_network_incident(self):
        d = Device("Synthetic device", "192.0.2.10", "controller", (), True)
        self.m.status[d.id] = {"id": d.id}
        network = self.m.store.incident(d.id, "unreachable")
        data = json.dumps({"device": d.id}).encode()
        req = urllib.request.Request(self.url + "/api/capture", data=data,
            headers={"Content-Type": "application/json", "X-Control4-Monitor": "1"})
        with urllib.request.urlopen(req) as r:
            manual = json.load(r)["incident"]
            self.assertEqual(r.status, 201)
        self.assertNotEqual(network, manual)
        self.m.store.recover(d.id)
        self.assertIsNone(self.m.store.export(manual)["metadata"]["recovered_at"])
        self.assertIsNotNone(self.m.store.export(network)["metadata"]["recovered_at"])
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(urllib.request.Request(self.url + "/api/capture", data=data))
        self.assertEqual(error.exception.code, 403)

    def test_device_api_and_discovery_preview(self):
        payload = dict(action='add', device=dict(name='Synthetic controller', host='192.0.2.10',
                                               kind='controller', tcp_ports='', ping=True))
        def post(path, data):
            req = urllib.request.Request(self.url + path, data=json.dumps(data).encode(),
                headers={'Content-Type': 'application/json', 'X-Control4-Monitor': '1'})
            with urllib.request.urlopen(req) as response:
                return json.load(response)
        self.assertEqual(len(post('/api/devices', payload)['devices']), 1)
        with patch('main.discover', return_value={'devices': [payload['device']], 'notice': 'test', 'errors': []}):
            self.assertTrue(post('/api/discover', {})['devices'][0]['already_added'])
        with self.assertRaises(urllib.error.HTTPError) as error:
            post('/api/devices', payload)
        self.assertEqual(error.exception.code, 400)


class SyslogTests(unittest.TestCase):
    def test_received_logs_are_preserved_and_source_allowlist_applies(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg, _ = load_options({})
            # Synthetic loopback target is constructed directly only in this test.
            d = Device("Synthetic syslog source", "127.0.0.1", "controller", (), True)
            m = Monitor(cfg, [d], Path(tmp))
            worker = threading.Thread(target=m.syslog_worker, daemon=True)
            worker.start()
            sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                deadline = time.monotonic() + 3
                while m.syslog_state == "starting" and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertTrue(m.syslog_state.startswith("listening"), m.syslog_state)
                sender.sendto(b"<3>test zigbee error", ("127.0.0.1", 5514))
                deadline = time.monotonic() + 3
                # The receiver commits the record before updating its status.
                while (not m.store.records() or m.snapshot()['devices'][0]['last_syslog'] is None) and time.monotonic() < deadline:
                    time.sleep(0.01)
                record = m.store.records()[0]
                self.assertEqual(record["kind"], "syslog")
                self.assertIn("zigbee error", record["payload"]["message"])
                self.assertIsNotNone(m.snapshot()["devices"][0]["last_syslog"])
                deadline = time.monotonic() + 3
                while not m.store.incidents() and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(m.store.incidents()[0]["trigger"], "syslog")
                self.assertEqual(len(m.store.export(m.store.incidents()[0]["id"])["records"]), 1)
            finally:
                sender.close(); m.stop.set(); worker.join(4); m.store.close()


if __name__ == "__main__":
    unittest.main()
