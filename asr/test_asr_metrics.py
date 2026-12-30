"""ASR usage is per request. These tests make no network or model calls."""
from contextlib import redirect_stdout
import asyncio
import io
from threading import Event
import unittest
from unittest.mock import Mock
import wave

import httpx

from server import Router, create_app, wav_only


def pcm(samples=16001):
    out = io.BytesIO()
    with wave.open(out, 'wb') as dst:
        dst.setparams((1, 2, 16000, 0, 'NONE', ''))
        dst.writeframes(bytes(samples * 2))
    return out.getvalue()


class ASRMetrics(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.local = Mock(return_value='private-text')
        self.remote = Mock(return_value='private-text')
        self.stdout = io.StringIO()
        self.enterContext(redirect_stdout(self.stdout))

    async def request(self, provider='local', secondary=None, audio=None):
        cfg = dict(provider=provider, local={'model': 'test'}, cloud={},
                   fallback=secondary is not None, fallback_provider=secondary)
        router = Router(cfg, lambda _: self.local, lambda _: self.remote, lambda: self.remote)
        app = create_app(router, 'private-token')
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://test',
                                         headers={'Authorization': 'Bearer private-token'}) as client:
                health = await client.get('/health')
                self.assertEqual(health.json(), dict(provider=provider, fallback=secondary is not None,
                                                     fallback_provider=secondary, local_ready=router.ready,
                                                     busy=False))
                reply = await client.post('/v1/audio/transcriptions',
                                          files={'file': ('private-name.wav', pcm() if audio is None else audio)})
        output = self.stdout.getvalue()
        self.assertNotIn('private-', output)
        line, = [s.split('ASR_TIMING ')[1] for s in output.splitlines() if 'ASR_TIMING ' in s]
        self.stdout.seek(0)
        self.stdout.truncate()
        return reply.status_code, line

    async def test_only_pcm_duration_and_effective_provider_are_counted(self):
        self.assertEqual(wav_only(pcm() + b'private-meta'), pcm())
        for n, ms in ((1, 1), (16000, 1000), (16001, 1001), (400000, 25000)):
            with self.subTest(samples=n):
                status, line = await self.request('deepseek', 'local', pcm(n) + b'private-meta')
                self.assertEqual(status, 200)
                self.assertRegex(line, rf'^status=200 total_ms=\d+ provider=deepseek audio_ms={ms} fallback=0$')
                self.remote.assert_called_with(pcm(n))
        self.local.assert_not_called()

    async def test_recovery_is_attributed_to_the_successful_engine(self):
        self.local.side_effect = ValueError('private-error')
        for name in ('deepseek', 'cloud'):
            _, line = await self.request('local', name)
            self.assertTrue(line.endswith(f'provider={name} audio_ms=1001 fallback=1'))
        self.local.side_effect = None
        self.remote.side_effect = ValueError('private-error')
        _, line = await self.request('deepseek', 'local')
        self.assertTrue(line.endswith('provider=local audio_ms=1001 fallback=1'))

    async def test_startup_fallback_and_valid_silent_result(self):
        self.local.load.side_effect = RuntimeError('private-error')
        self.remote.return_value = ''
        status, line = await self.request('local', 'deepseek')
        self.assertEqual(status, 200)
        self.assertTrue(line.endswith('provider=deepseek audio_ms=1001 fallback=1'))

    async def test_failed_requests_have_no_billable_audio(self):
        self.remote.side_effect = RuntimeError('private-error')
        for expected, audio in [(400, b'invalid'), (503, pcm())]:
            status, line = await self.request('deepseek', audio=audio)
            self.assertEqual(status, expected)
            self.assertRegex(line, rf'^status={expected} total_ms=\d+ provider=none$')
        self.remote.assert_called_once()

    async def test_health_tracks_an_in_progress_request(self):
        entered, release = Event(), Event()

        def hold(audio):
            entered.set()
            release.wait(5)
            return 'private-text'

        self.local.side_effect = hold
        router = Router(dict(provider='local', local={'model': 'demo'}), local_factory=lambda _: self.local)
        app = create_app(router)
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
                async def post():
                    return await client.post('/v1/audio/transcriptions', files={'file': ('test.wav', pcm())})
                task = asyncio.create_task(post())
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                    self.assertIs((await client.get('/health')).json()['busy'], True)
                    self.assertEqual((await post()).status_code, 429)
                finally:
                    release.set()
                    self.assertEqual((await task).status_code, 200)
                self.assertIs((await client.get('/health')).json()['busy'], False)
        self.assertRegex(self.stdout.getvalue(), r'status=429 total_ms=\d+ provider=none')
