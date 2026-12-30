"""Offline checks for the local PCM path and the serial idle warmer."""
import asyncio
from contextlib import asynccontextmanager, redirect_stdout
import io
import struct
from threading import Event, get_ident
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import httpx
import numpy as np

from server import Local, Router, create_app
from test_asr_metrics import pcm


class LocalWarming(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.out = self.enterContext(redirect_stdout(io.StringIO()))
        self.local = Local('offline-test')
        self.calls = []
        self.idle = Event()
        self.local.load = Mock(side_effect=lambda: self.calls.append(('load', get_ident())))
        self.local.model = Mock()
        self.local.model.generate.side_effect = self.generate
        self.remote = Mock(return_value='云端回复')
        self.cfg = dict(provider='local', fallback=True, fallback_provider='deepseek',
                        slow_fallback=True, local={'model': 'offline-test'})

    def generate(self, samples, *, language, max_tokens):
        if max_tokens == 2:
            if any(kind == 'warm' for kind, _ in self.calls):
                self.idle.set()
            self.calls.append(('warm', get_ident()))
        else:
            self.calls.append(('speech', get_ident()))
        return SimpleNamespace(text=' 测试回复 ', generation_tokens=1)

    @asynccontextmanager
    async def gateway(self):
        router = Router(self.cfg, local_factory=lambda _: self.local,
                        deepseek_factory=lambda: self.remote)
        app = create_app(router)
        async with app.router.lifespan_context(app):
            self.engine = app.state.engine
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://test', trust_env=False) as client:
                yield client

    async def post(self, client, audio):
        return await client.post('/v1/audio/transcriptions',
                                 files={'file': ('offline.wav', audio, 'audio/wav')})

    async def test_start_idle_and_speech_share_serial_model_worker(self):
        delay = 0.05
        with patch('server.IDLE_SECONDS', delay):
            async with self.gateway() as client:
                self.assertEqual([op for op, _ in self.calls], ['load', 'warm'])
                response = await self.post(client, pcm(400))
                self.assertEqual(response.json(), {'text': '测试回复'})
                self.assertTrue(await asyncio.to_thread(self.idle.wait, 1.5))
        self.assertEqual([op for op, _ in self.calls], ['load', 'warm', 'speech', 'warm'])
        self.assertEqual(len({thread for _, thread in self.calls}), 1)
        self.assertNotEqual(self.calls[0][1], get_ident())
        for call in self.local.model.generate.call_args_list[::2]:
            samples, = call.args
            self.assertEqual(samples.dtype, np.float32)
            self.assertEqual(samples.shape, (16000,))
            self.assertFalse(samples.any())
            self.assertEqual(call.kwargs, {'language': 'Chinese', 'max_tokens': 2})
        self.remote.assert_not_called()
        self.assertEqual(self.out.getvalue().count('ASR_TIMING '), 1)

    async def test_elapsed_busy_time_does_not_count_as_idle_time(self):
        entered, release = Event(), Event()
        delay = 0.05
        def blocked(samples, **kwargs):
            if kwargs['max_tokens'] != 2:
                entered.set()
                release.wait(3)
            return self.generate(samples, **kwargs)
        self.local.model.generate.side_effect = blocked
        with patch('server.IDLE_SECONDS', delay):
            async with self.gateway() as client:
                pending = asyncio.create_task(self.post(client, pcm(400)))
                try:
                    self.assertTrue(await asyncio.to_thread(entered.wait, 1.5))
                    await asyncio.sleep(2 * delay)
                    self.assertFalse(self.idle.is_set())
                finally:
                    released = time.monotonic()
                    release.set()
                    self.assertEqual((await pending).status_code, 200)
                self.assertTrue(await asyncio.to_thread(self.idle.wait, 1.5))
                self.assertGreaterEqual(time.monotonic() - released, delay * .95)
        self.remote.assert_not_called()

    async def test_failed_warmups_do_not_upload_or_break_next_request(self):
        def fail_warm(samples, **kwargs):
            result = self.generate(samples, **kwargs)
            if kwargs['max_tokens'] == 2:
                raise RuntimeError('private-warm-error')
            return result
        self.local.model.generate.side_effect = fail_warm
        with patch('server.IDLE_SECONDS', 0.05):
            async with self.gateway() as client:
                self.assertTrue(await asyncio.to_thread(self.idle.wait, 1.5))
                response = await self.post(client, pcm(400))
                self.assertEqual(response.headers['X-ASR-Provider'], 'local')
                self.assertEqual(response.json(), {'text': '测试回复'})
        self.remote.assert_not_called()
        self.assertNotIn('private-warm-error', self.out.getvalue())
        self.assertIn('first=1 warm_age_s=na', self.out.getvalue())
        self.assertGreaterEqual(self.out.getvalue().count('status=RuntimeError'), 2)

    async def test_warm_age_and_worker_queue_are_measured_separately(self):
        blocked, release = Event(), Event()
        def hold_idle(samples, **kwargs):
            if kwargs['max_tokens'] == 2 and any(kind == 'warm' for kind, _ in self.calls):
                blocked.set()
                release.wait(3)
            return self.generate(samples, **kwargs)
        self.local.model.generate.side_effect = hold_idle
        with patch('server.IDLE_SECONDS', 0.05):
            async with self.gateway() as client:
                try:
                    self.assertTrue(await asyncio.to_thread(blocked.wait, 1.5))
                    # Simulate a previous successful warm some time ago, independent of the timer.
                    self.engine.last_successful_warm = time.monotonic() - 123
                    pending = asyncio.create_task(self.post(client, pcm(16000)))
                    async with asyncio.timeout(1.5):
                        while not self.engine.pending:
                            await asyncio.sleep(0.001)
                    await asyncio.sleep(0.04)
                finally:
                    release.set()
                self.assertEqual((await pending).status_code, 200)
        output = self.out.getvalue()
        self.assertIn('first=1 warm_age_s=123 warming=1', output)
        event, = [s for s in output.splitlines() if ' ASR_ENGINE ' in s]
        fields = dict(item.split('=') for item in event.split()[3:])
        self.assertGreaterEqual(int(fields['queue_ms']), 35)
        self.assertAlmostEqual(int(fields['end_ms']), int(fields['queue_ms']) + int(fields['run_ms']), delta=5)
        self.remote.assert_not_called()

    async def test_online_primary_does_not_warm_its_local_backup(self):
        self.cfg.update(provider='deepseek', slow_fallback=False)
        with patch('server.IDLE_SECONDS', 0.05):
            async with self.gateway() as client:
                self.assertTrue((await client.get('/health')).json()['local_ready'])
                await asyncio.sleep(0.1)
        self.local.model.generate.assert_not_called()
        self.remote.assert_not_called()

    async def test_failed_local_load_never_warms_or_triggers_background_upload(self):
        self.local.load.side_effect = RuntimeError('private-load-error')
        with patch('server.IDLE_SECONDS', 0.05):
            async with self.gateway() as client:
                self.assertFalse((await client.get('/health')).json()['local_ready'])
                await asyncio.sleep(0.1)
        self.local.model.generate.assert_not_called()
        self.remote.assert_not_called()
        self.assertNotIn('private-load-error', self.out.getvalue())

    async def test_pcm16_little_endian_to_float32_without_header_or_metadata(self):
        values = [-32768, -513, 0, 256, 32767]
        audio = pcm(len(values))[:-2 * len(values)] + struct.pack('<5h', *values)
        async with self.gateway() as client:
            response = await self.post(client, audio + b'extra-metadata')
        self.assertEqual(response.json(), {'text': '测试回复'})
        samples, = self.local.model.generate.call_args.args
        self.assertEqual(samples.dtype, np.float32)
        np.testing.assert_array_equal(samples, np.asarray(values, dtype=np.float32) / 32768)
        self.remote.assert_not_called()

    async def test_token_cutoff_never_returns_partial_command_or_retries(self):
        def cut_off(samples, *, language, max_tokens):
            return SimpleNamespace(text='打开空调', generation_tokens=max_tokens)
        self.local.model.generate.side_effect = cut_off
        async with self.gateway() as client:
            for frames in (16000, 25 * 16000):
                response = await self.post(client, pcm(frames))
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.headers['X-ASR-Provider'], 'local')
                self.assertEqual(response.json(), {'text': ''})
            self.assertEqual((await self.post(client, pcm(400)[:-2])).status_code, 400)
        self.assertEqual(self.local.model.generate.call_count, 3)
        self.assertNotIn('打开空调', self.out.getvalue())
        self.remote.assert_not_called()
