"""Deployment defaults. Never use the developer's credentials or model."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import server


class Deployment(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.token = self.folder / 'asr.token'
        self.enterContext(patch.object(server, 'TOKEN_FILE', self.token))
        self.enterContext(patch.dict(os.environ, {}, clear=True))

    def test_example_cannot_upload_on_local_failure(self):
        data = (server.ROOT / 'config.example.yaml').read_bytes()
        with patch.object(server, 'ROOT', self.folder):
            with self.assertRaises(SystemExit):
                server.read_config()
            (self.folder / 'config.yaml').write_bytes(data)
            local, cloud = Mock(), Mock()
            local.side_effect = RuntimeError('local unavailable')
            router = server.Router(server.read_config(), lambda _: local, cloud, cloud)
            router.start()
            self.assertFalse(router.slow_fallback)
            with self.assertRaises(RuntimeError):
                router.transcribe(b'test')
            cloud.assert_not_called()

    def test_loopback_by_default_and_restricted_lan(self):
        self.assertEqual(server.listener(), ('127.0.0.1', ''))
        os.environ['XIAOAI_BIND'] = '10.0.0.2'
        with self.assertRaises(SystemExit):
            server.listener()
        os.environ['XIAOAI_TOKEN'] = 't' * 32
        self.assertEqual(server.listener(), ('10.0.0.2', 't' * 32))
        for host in ('0.0.0.0', '203.0.113.1', '169.254.1.2'):
            os.environ['XIAOAI_BIND'] = host
            with self.assertRaises(SystemExit):
                server.listener()

    def test_managed_token_must_be_private(self):
        self.token.write_text('k' * 32 + '\n')
        self.token.chmod(0o644)
        with self.assertRaises(SystemExit):
            server.listener()
        self.token.chmod(0o600)
        self.assertEqual(server.listener()[1], 'k' * 32)
        os.environ['XIAOAI_TOKEN'] = 't' * 32
        self.assertEqual(server.listener()[1], 't' * 32)
        del os.environ['XIAOAI_TOKEN']
        target = self.token.rename(self.folder / 'other')
        self.token.symlink_to(target)
        with self.assertRaises(SystemExit):
            server.listener()
