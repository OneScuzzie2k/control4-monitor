import io
import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'control4_monitor' / 'app'))
from core import load_options
from main import Monitor
from logreader import read_logs, fingerprint


class RemoteFile(io.BytesIO):
    def stat(self):
        return SimpleNamespace(st_size=len(self.getvalue()))


class SFTP:
    def __init__(self, data):
        self.data = data

    def listdir_attr(self, folder):
        if folder != '/var/log':
            raise OSError('not available')
        return [SimpleNamespace(filename=name, st_mode=stat.S_IFREG) for name in self.data]

    def open(self, path, mode):
        assert mode == 'rb', 'Remote writes are forbidden'
        return RemoteFile(self.data[path.rsplit('/', 1)[1]])

    def close(self):
        pass


class LogReaderTests(unittest.TestCase):
    def test_tail_append_rotation_and_no_arbitrary_files(self):
        files = SFTP({'zap.log': b'a' * 40000, 'secret.txt': b'never read'})
        offsets = {}
        messages, paths = read_logs(files, offsets)
        self.assertEqual(paths, ['/var/log/zap.log'])
        self.assertEqual(len(messages[0]['message']), 16384)
        self.assertTrue(messages[0]['initial_tail'])
        self.assertEqual(read_logs(files, offsets)[0], [])
        files.data['zap.log'] += b'new data\n'
        self.assertEqual(read_logs(files, offsets)[0][0]['message'], 'new data\n')
        files.data['zap.log'] = b'rotated\n'
        message = read_logs(files, offsets)[0][0]
        self.assertTrue(message['rotated'])
        self.assertEqual(message['message'], 'rotated\n')

    def test_short_growing_file_is_not_misclassified_as_rotated(self):
        files, offsets = SFTP({'zserver2': b'one\n'}), {}
        read_logs(files, offsets)
        files.data['zserver2'] += b'two\n'
        result = read_logs(files, offsets)[0][0]
        self.assertEqual(result['message'], 'two\n')
        self.assertFalse(result['rotated'])

    def test_credentials_stay_outside_status_evidence_and_exports(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, devices = load_options({'devices': [dict(name='Example', host='192.0.2.10', tcp_ports='22')]})
            monitor = Monitor(cfg, devices, Path(directory))
            reader, device_id = monitor.log_reader, devices[0].id
            payload = dict(device=device_id, action='connect', username='logreader', password='LOCAL-TEST-SECRET',
                           fingerprint='SHA256:' + 'a' * 43, confirmed=True)
            fake_session = SimpleNamespace(close=lambda: None)
            try:
                with patch.object(reader, 'connect', return_value=(fake_session, SFTP({'zap': b'line\n'}))):
                    reader.configure(payload)
                    reader.poll(device_id)
                self.assertIn('LOCAL-TEST-SECRET', reader.path.read_text())
                public = json.dumps([monitor.snapshot(), monitor.device_config(), monitor.store.export()])
                self.assertNotIn('LOCAL-TEST-SECRET', public)
                self.assertNotIn('logreader', public)
                self.assertEqual(monitor.store.records(device_id)[0]['kind'], 'device_log')
                reader.configure(dict(device=device_id, action='disconnect'))
                self.assertNotIn('LOCAL-TEST-SECRET', reader.path.read_text())
            finally:
                monitor.store.close()

    def test_failed_connection_does_not_store_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, devices = load_options({'devices': [dict(name='Example', host='192.0.2.10')]})
            monitor = Monitor(cfg, devices, Path(directory))
            try:
                with patch.object(monitor.log_reader, 'connect', side_effect=OSError('denied')):
                    with self.assertRaises(OSError):
                        monitor.log_reader.configure(dict(device=devices[0].id, action='connect', username='reader',
                            password='secret', fingerprint='SHA256:' + 'a' * 43, confirmed=True))
                self.assertFalse(monitor.log_reader.path.exists())
                self.assertEqual(monitor.log_reader.credentials, {})
            finally:
                monitor.store.close()

    def test_changed_host_key_is_rejected_before_password_authentication(self):
        with tempfile.TemporaryDirectory() as directory:
            cfg, devices = load_options({'devices': [dict(name='Example', host='192.0.2.10')]})
            monitor = Monitor(cfg, devices, Path(directory))
            authenticated = []
            session = SimpleNamespace(get_remote_server_key=lambda: SimpleNamespace(asbytes=lambda: b'new key'),
                close=lambda: None, auth_password=lambda *args, **kw: authenticated.append(True))
            try:
                with patch.dict(sys.modules, {'paramiko': SimpleNamespace()}), patch('logreader.transport', return_value=session):
                    with self.assertRaisesRegex(ValueError, 'host key changed'):
                        monitor.log_reader.connect(devices[0], dict(fingerprint='SHA256:' + 'a' * 43))
                self.assertEqual(authenticated, [])
            finally:
                monitor.store.close()
