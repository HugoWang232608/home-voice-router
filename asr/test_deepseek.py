"""Offline DeepSeek ASR checks. Only generated WAVs and in-memory transports."""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx

from server import DeepSeek, Router, create_app
from test_asr import clip


class TestDeepSeek(unittest.TestCase):
    def client(self, handler):
        key = 'sk-' + 'a' * 32
        self.enterContext(patch.dict('os.environ', {'DEEPSEEK_API_KEY': key}))
        tmp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch('server.ROUTER_STORE', Path(tmp) / 'missing.json'))
        client = DeepSeek(transport=httpx.MockTransport(handler))
        self.addCleanup(client.close)
        return client

    def test_upload_one_wav_and_read_text(self):
        def respond(request):
            self.assertEqual(request.method, 'POST')
            self.assertEqual(str(request.url), 'https://api.deepseek.com/v1/tools/asr')
            self.assertEqual(request.headers['authorization'], 'Bearer sk-' + 'a' * 32)
            self.assertTrue(request.headers['content-type'].startswith('multipart/form-data;'))
            self.assertEqual(request.content.count(b'Content-Disposition:'), 1)
            self.assertIn(b'name="file"', request.content)
            self.assertIn(clip(), request.content)
            return httpx.Response(200, json={'text': '  空调调到二十六度。\n', 'duration_ms': 100})

        self.assertEqual(self.client(respond)(clip()), '空调调到二十六度。')

    def test_empty_text_is_a_success_but_bad_responses_fail(self):
        replies = [httpx.Response(200, json={'text': '   '}),
                   httpx.Response(200, json={}), httpx.Response(200, json={'text': 42}),
                   httpx.Response(200, text='not JSON'), httpx.Response(503)]
        send = Mock(side_effect=replies)
        client = self.client(send)
        self.assertEqual(client(clip()), '')
        for error in (ValueError, ValueError, ValueError, httpx.HTTPError):
            with self.assertRaises(error):
                client(clip())
        self.assertEqual(send.call_count, len(replies))

    def test_no_redirect_of_audio(self):
        send = Mock(return_value=httpx.Response(307, headers={'location': 'https://example.org/'}))
        with self.assertRaises(httpx.HTTPError):
            self.client(send)(clip())
        send.assert_called_once()

    def test_missing_credentials_rejected_before_start(self):
        with TemporaryDirectory() as tmp, \
             patch.dict('os.environ', {'DEEPSEEK_API_KEY': ''}), \
             patch('server.ROUTER_STORE', Path(tmp) / 'missing.json'), \
             self.assertRaises(ValueError):
            Router({'provider': 'deepseek', 'fallback': False})


class TestDeepSeekGateway(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.local = Mock(return_value='本地识别')
        self.deepseek = Mock(return_value='在线识别')
        self.lf = Mock(return_value=self.local)
        self.df = Mock(return_value=self.deepseek)
        self.cf = Mock(side_effect=AssertionError('unexpected DashScope call'))

    async def post(self, wav=None, key='test', **params):
        cfg = {'provider': 'deepseek', 'fallback': False, 'local': {'model': 'demo'}, **params}
        app = create_app(Router(cfg, self.lf, self.cf, self.df), 'test')
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://test') as client:
                return await client.post('/v1/audio/transcriptions',
                    headers={'Authorization': 'Bearer ' + key},
                    files={'file': ('input.wav', clip() if wav is None else wav, 'audio/wav')},
                    data={'model': 'deepseek', 'provider': 'deepseek'})

    async def test_client_cannot_opt_in_to_upload(self):
        r = await self.post(provider='local')
        self.assertEqual(r.headers['X-ASR-Provider'], 'local')
        self.df.assert_not_called()

    async def test_auth_and_validation_before_upload(self):
        self.assertEqual((await self.post(key='bad')).status_code, 401)
        self.assertEqual((await self.post(clip(8000))).status_code, 400)
        self.deepseek.assert_not_called()

    async def test_online_only_strips_metadata_and_closes_client(self):
        r = await self.post(clip() + b'private-metadata')
        self.assertEqual(r.json(), {'text': '在线识别'})
        self.assertEqual(r.headers['X-ASR-Provider'], 'deepseek')
        self.lf.assert_not_called()
        self.deepseek.assert_called_once_with(clip())
        self.deepseek.close.assert_called_once()

    async def test_online_only_failure_is_not_a_silent_switch(self):
        self.deepseek.side_effect = httpx.ReadTimeout('sensitive')
        r = await self.post()
        self.assertEqual(r.status_code, 503)
        self.assertNotIn('sensitive', r.text)
        self.lf.assert_not_called()

    async def test_online_fallback_only_on_error(self):
        self.deepseek.side_effect = ['', httpx.ReadTimeout('timeout')]
        self.assertEqual((await self.post(fallback=True)).json(), {'text': ''})
        self.local.assert_not_called()
        r = await self.post(fallback=True)
        self.assertEqual(r.headers['X-ASR-Provider'], 'local')
        self.assertEqual(r.json(), {'text': '本地识别'})
        self.local.assert_called_once_with(clip())

    async def test_local_fallback_only_on_error(self):
        config = dict(provider='local', fallback=True, fallback_provider='deepseek')
        self.local.side_effect = ['', RuntimeError('failed')]
        self.assertEqual((await self.post(**config)).json(), {'text': ''})
        self.deepseek.assert_not_called()
        r = await self.post(**config)
        self.assertEqual(r.headers['X-ASR-Provider'], 'deepseek')
        self.deepseek.assert_called_once_with(clip())

    async def test_invalid_fallback_never_selects_an_unintended_cloud(self):
        with self.assertRaises(ValueError):
            await self.post(provider='local', fallback=True, fallback_provider='typo')
        self.df.assert_not_called()
        self.cf.assert_not_called()

class TestPrivateSettings(unittest.TestCase):
    def test_router_key_opt_in_and_permissions(self):
        with TemporaryDirectory() as tmp, patch.dict('os.environ', {'DEEPSEEK_API_KEY': ''}):
            path = Path(tmp) / 'settings.json'
            path.write_text('{"token": "not-an-asr-key", "deepseek_key": "fixture-key"}')
            path.chmod(0o600)
            with patch('server.ROUTER_STORE', path):
                requests = []
                def respond(request):
                    requests.append(request)
                    return httpx.Response(200, json={'text': '你好'})
                client = DeepSeek(transport=httpx.MockTransport(respond))
                self.addCleanup(client.close)
                self.assertEqual(client(clip()), '你好')
                self.assertEqual(requests[0].headers['authorization'], 'Bearer fixture-key')
                self.assertNotIn(b'not-an-asr-key', requests[0].content)
                path.chmod(0o644)
                with self.assertRaises(ValueError):
                    DeepSeek(transport=httpx.MockTransport(respond))
                with patch.dict('os.environ', {'DEEPSEEK_API_KEY': 'override'}):
                    client = DeepSeek(transport=httpx.MockTransport(respond))
                    self.addCleanup(client.close)
                    self.assertEqual(client(clip()), '你好')
                    self.assertEqual(requests[-1].headers['authorization'], 'Bearer override')

    def test_local_load_error_and_no_double_fallback(self):
        local, remote = Mock(), Mock()
        local.load.side_effect = RuntimeError('cannot load local')
        remote.side_effect = httpx.ReadTimeout('timeout')
        router = Router(dict(provider='local', fallback=True, fallback_provider='deepseek',
                             local={'model': 'fake'}), local_factory=lambda _: local,
                        deepseek_factory=lambda: remote)
        self.addCleanup(router.close)
        router.start()
        with self.assertRaises(httpx.ReadTimeout):
            router.transcribe(clip())
        local.assert_not_called()
        remote.assert_called_once_with(clip())
