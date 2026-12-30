"""Exercise the single-speaker ASR gateway in memory. No real model, socket or recording."""
import asyncio
from contextlib import asynccontextmanager, redirect_stdout
from io import StringIO
from threading import Event
import unittest
from unittest.mock import Mock, patch

import httpx

from server import Router, create_app
from test_asr_metrics import pcm


DELAY = 0.05
FIRST = pcm(16000)[:-32000] + b'\x00\x04\x00\xfc' * 8000
SECOND = pcm(16000)[:-32000] + b'\x00\x02\x00\xfe' * 8000


class SlowFallback(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.enterContext(patch('server.SLOW_SECONDS', DELAY))
        self.out = self.enterContext(redirect_stdout(StringIO()))
        self.cfg = dict(provider='local', fallback=True, fallback_provider='deepseek',
                        slow_fallback=True, local={'model': 'mock'}, cloud={})
        self.local = Mock(return_value='本机回复')
        self.cloud = Mock(return_value='云端回复')
        self.started, self.release = Event(), Event()
        self.sent, self.finish = Event(), Event()

    def router(self):
        return Router(self.cfg, lambda _: self.local,
                      Mock(side_effect=AssertionError('unexpected backend')), lambda: self.cloud)

    @asynccontextmanager
    async def gateway(self):
        app = create_app(self.router(), token='t')
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://test', trust_env=False,
                                         headers={'Authorization': 'Bearer ' + 't'}) as self.client:
                try:
                    yield
                finally:
                    # Unblock every worker before shutdown, even on assertion failure.
                    self.release.set()
                    self.finish.set()

    async def post(self, raw=FIRST, **kwargs):
        return await self.client.post('/v1/audio/transcriptions',
                                      files={'file': ('test.wav', raw, 'audio/wav')}, **kwargs)

    def check(self, response, provider, text):
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['X-ASR-Provider'], provider)
        self.assertEqual(response.json(), {'text': text})

    async def wait(self, event):
        self.assertTrue(await asyncio.to_thread(event.wait, 1.5))

    def records(self, tag):
        return [dict(field.split('=', 1) for field in line.split()[3:])
                for line in self.out.getvalue().splitlines() if f' {tag} ' in line]

    def engines(self, detail):
        return {row['engine']: row for row in self.records('ASR_ENGINE') if row['req'] == detail['req']}

    def slow_local(self, audio):
        self.started.set()
        if not self.release.wait(3):
            raise RuntimeError('test wait expired')
        return '本机回复'

    def slow_cloud(self, audio):
        self.sent.set()
        if not self.finish.wait(3):
            raise RuntimeError('test wait expired')
        return '云端回复'

    async def test_fast_local_including_empty_result_never_uploads(self):
        self.local.side_effect = ['本机回复', '']
        async with self.gateway():
            self.assertTrue((await self.client.get('/health')).json()['slow_fallback'])
            self.check(await self.post(), 'local', '本机回复')
            self.check(await self.post(), 'local', '')
            await asyncio.sleep(DELAY * 1.5)
        self.cloud.assert_not_called()
        first, second = self.records('ASR_DETAIL')
        self.assertEqual((first['first'], second['first']), ('1', '0'))
        self.assertNotEqual(first['req'], second['req'])
        self.assertEqual(first['warm_age_s'], 'na')
        for row in (first, second):
            self.assertEqual(row['audio_ms'], '1000')
            self.assertEqual(set(self.engines(row)), {'local'})
            self.assertEqual(self.engines(row)['local']['status'], 'ok')

    async def test_late_online_time_cannot_delay_or_change_result(self):
        self.local.side_effect = self.slow_local
        self.cloud.side_effect = self.slow_cloud
        async with self.gateway():
            task = asyncio.create_task(self.post())
            await self.wait(self.sent)
            self.release.set()
            self.check(await asyncio.wait_for(task, 1.5), 'local', '本机回复')
            detail, = self.records('ASR_DETAIL')
            self.assertEqual((detail['trigger'], detail['result']), ('slow', 'local'))
            self.assertEqual(set(self.engines(detail)), {'local'})
            await asyncio.sleep(0.02)
            self.finish.set()
        engines = self.engines(detail)
        self.assertEqual(set(engines), {'local', 'deepseek'})
        self.assertEqual(len(self.records('ASR_TIMING')), 1)
        self.assertEqual(len(self.records('ASR_ENGINE')), 2)
        self.assertGreater(int(engines['deepseek']['end_ms']), int(detail['recognize_ms']))
        self.assertGreaterEqual(int(engines['deepseek']['run_ms']), 15)
        for event in engines.values():
            self.assertEqual(event['status'], 'ok')
            self.assertGreaterEqual(int(event['queue_ms']), 0)
            self.assertGreaterEqual(int(event['end_ms']), int(event['run_ms']))
        self.assertNotIn('回复', self.out.getvalue())

    async def test_sequential_fallback_times_only_engines_that_ran(self):
        self.cfg['slow_fallback'] = False
        self.local.side_effect = RuntimeError('private-message')
        async with self.gateway():
            self.check(await self.post(), 'deepseek', '云端回复')
        detail, = self.records('ASR_DETAIL')
        self.assertEqual(detail['result'], 'deepseek')
        engines = self.engines(detail)
        self.assertEqual(engines['local']['status'], 'error')
        self.assertEqual(engines['deepseek']['status'], 'ok')
        self.assertEqual(engines['deepseek']['queue_ms'], '0')
        self.assertNotIn('private-message', self.out.getvalue())

    async def test_cloud_wins_only_after_threshold(self):
        self.local.side_effect = self.slow_local
        async with self.gateway():
            start = asyncio.get_running_loop().time()
            r = await asyncio.wait_for(self.post(), 1.5)
            self.assertGreaterEqual(asyncio.get_running_loop().time() - start, DELAY * .95)
            self.assertTrue(self.started.is_set())
            self.check(r, 'deepseek', '云端回复')
        self.cloud.assert_called_once_with(FIRST)
        self.assertEqual(self.out.getvalue().count('ASR_TIMING '), 1)
        self.assertIn('provider=deepseek audio_ms=1000 fallback=1 slow=1', self.out.getvalue())

    async def test_late_local_exception_cannot_trigger_second_upload_or_mix_turns(self):
        def local(audio):
            if audio == FIRST:
                self.slow_local(audio)
                raise RuntimeError('test-secret')
            return '第二轮'
        self.local.side_effect = local
        async with self.gateway():
            self.check(await asyncio.wait_for(self.post(), 1.5), 'deepseek', '云端回复')
            self.release.set()
            self.check(await self.post(SECOND), 'local', '第二轮')
        self.cloud.assert_called_once_with(FIRST)
        self.assertNotIn('test-secret', self.out.getvalue())
        first, second = self.records('ASR_DETAIL')
        self.assertEqual(self.engines(first)['local']['status'], 'error')
        self.assertEqual(self.engines(first)['deepseek']['status'], 'ok')
        self.assertEqual(self.engines(second)['local']['status'], 'ok')

    async def test_local_wins_after_upload_and_late_cloud_cannot_change_next_turn(self):
        self.local.side_effect = lambda audio: self.slow_local(audio) if audio == FIRST else '第二轮'
        self.cloud.side_effect = self.slow_cloud
        async with self.gateway():
            pending = asyncio.create_task(self.post())
            await self.wait(self.sent)
            # While waiting for either result, a concurrent request must not enter a second race.
            self.assertEqual((await self.post(SECOND)).status_code, 429)
            self.release.set()
            self.check(await asyncio.wait_for(pending, 1.5), 'local', '本机回复')
            self.check(await asyncio.wait_for(self.post(SECOND), 1.5), 'local', '第二轮')
        self.cloud.assert_called_once_with(FIRST)
        self.assertNotIn('云端回复', self.out.getvalue())
        self.assertEqual(self.out.getvalue().count('provider=local audio_ms=1000 fallback=0 slow=1'), 1)

    async def test_queued_online_job_is_cancelled_if_local_finishes_first(self):
        # The previous online job is still running, but it must not force the next upload.
        second_started, finish_second = Event(), Event()
        def local(audio):
            if audio == FIRST:
                return self.slow_local(audio)
            second_started.set()
            finish_second.wait(3)
            return '第二轮'
        self.local.side_effect = local
        self.cloud.side_effect = self.slow_cloud
        async with self.gateway():
            first = asyncio.create_task(self.post())
            await self.wait(self.sent)
            self.release.set()
            self.check(await first, 'local', '本机回复')
            second = asyncio.create_task(self.post(SECOND))
            try:
                await self.wait(second_started)
                await asyncio.sleep(DELAY * 2)
            finally:
                finish_second.set()
            self.check(await second, 'local', '第二轮')
        self.cloud.assert_called_once_with(FIRST)
        self.assertEqual(self.out.getvalue().count(' slow=1'), 1)
        self.assertIn('trigger=cancelled', self.out.getvalue())
        _, second = self.records('ASR_DETAIL')
        queued = self.engines(second)['deepseek']
        self.assertEqual(queued['status'], 'cancelled')
        self.assertNotIn('run_ms', queued)

    async def test_remote_failure_does_not_cancel_valid_local(self):
        self.local.side_effect = self.slow_local
        def fail(audio):
            self.sent.set()
            raise httpx.ReadTimeout('test-secret')
        self.cloud.side_effect = fail
        async with self.gateway():
            pending = asyncio.create_task(self.post())
            await self.wait(self.sent)
            self.release.set()
            self.check(await pending, 'local', '本机回复')
        self.cloud.assert_called_once_with(FIRST)
        self.assertNotIn('test-secret', self.out.getvalue())

    async def test_local_fails_after_threshold_waits_for_same_remote(self):
        def fail(audio):
            self.slow_local(audio)
            raise RuntimeError('test-secret')
        self.local.side_effect = fail
        self.cloud.side_effect = self.slow_cloud
        async with self.gateway():
            pending = asyncio.create_task(self.post())
            await self.wait(self.sent)
            self.release.set()
            self.finish.set()
            self.check(await pending, 'deepseek', '云端回复')
        self.cloud.assert_called_once_with(FIRST)

    async def test_both_fail_no_retry_and_no_private_error(self):
        self.local.side_effect = RuntimeError('test-secret')
        self.cloud.side_effect = httpx.ReadTimeout('test-secret')
        async with self.gateway():
            r = await self.post()
            self.assertEqual(r.status_code, 503)
            self.assertNotIn('test-secret', r.text)
        self.cloud.assert_called_once_with(FIRST)
        self.assertNotIn('test-secret', self.out.getvalue())

    async def test_empty_remote_result_is_also_final(self):
        self.local.side_effect = self.slow_local
        self.cloud.return_value = ''
        async with self.gateway():
            self.check(await asyncio.wait_for(self.post(), 1.5), 'deepseek', '')
        self.cloud.assert_called_once_with(FIRST)

    async def test_exception_only_mode_waits_for_local_even_if_client_opts_in(self):
        for explicit in (False, True):
            if explicit:
                self.cfg['slow_fallback'] = False
            else:
                self.cfg.pop('slow_fallback')
            self.started.clear()
            self.release.clear()
            self.local.side_effect = self.slow_local
            async with self.gateway():
                task = asyncio.create_task(self.post(data={'slow_fallback': 'true'}))
                await self.wait(self.started)
                await asyncio.sleep(DELAY * 2)
                self.cloud.assert_not_called()
                self.release.set()
                self.check(await task, 'local', '本机回复')
                self.local.side_effect = RuntimeError('failure')
                self.check(await self.post(), 'deepseek', '云端回复')
            self.cloud.assert_called_once_with(FIRST)
            self.cloud.reset_mock()

    async def test_wrong_token_or_invalid_audio_never_processed(self):
        async with self.gateway():
            self.assertEqual((await self.post(headers={'Authorization': 'Bearer invalid'})).status_code, 401)
            self.assertEqual((await self.post(b'bad audio')).status_code, 400)
        self.local.assert_not_called()
        self.cloud.assert_not_called()

    def test_only_explicit_local_to_deepseek_supports_slow_fallback(self):
        cfg = self.cfg.copy()
        for altered in (dict(fallback=False), dict(provider='deepseek'), dict(fallback_provider='cloud'),
                        dict(slow_fallback='true'), dict(slow_fallback=1)):
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                self.cfg = dict(cfg, **altered)
                self.router()

    async def test_second_turn_can_finish_while_first_local_worker_is_still_busy(self):
        self.local.side_effect = self.slow_local
        self.cloud.side_effect = lambda audio: '云端一' if audio == FIRST else '云端二'
        async with self.gateway():
            self.check(await asyncio.wait_for(self.post(), 1.5), 'deepseek', '云端一')
            # Health guards the model against a restart even when an HTTP response has gone out.
            self.assertTrue((await self.client.get('/health')).json()['busy'])
            self.check(await asyncio.wait_for(self.post(SECOND), 1.5), 'deepseek', '云端二')
        self.assertEqual([c.args[0] for c in self.cloud.call_args_list], [FIRST, SECOND])
        # No stale inference starts when the worker finally becomes free.
        self.local.assert_called_once_with(FIRST)
        first, second = self.records('ASR_DETAIL')
        self.assertEqual(self.engines(first)['local']['status'], 'ok')
        queued = self.engines(second)['local']
        self.assertEqual(queued['status'], 'cancelled')
        self.assertGreaterEqual(int(queued['queue_ms']), DELAY * 900)
        self.assertNotIn('run_ms', queued)

    async def test_cancel_before_deadline_cannot_upload_after_a_late_local_error(self):
        def fail_late(audio):
            self.slow_local(audio)
            raise RuntimeError('test-secret')
        self.local.side_effect = fail_late
        with patch('server.SLOW_SECONDS', 1):
            async with self.gateway():
                pending = asyncio.create_task(self.post())
                await self.wait(self.started)
                pending.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await pending
                self.release.set()
        self.cloud.assert_not_called()
        self.assertNotIn('test-secret', self.out.getvalue())

    async def test_stalled_local_then_both_fail_never_retries(self):
        def fail_late(audio):
            self.slow_local(audio)
            raise RuntimeError('test-secret')
        def fail_online(audio):
            self.sent.set()
            raise httpx.ReadTimeout('test-secret')
        self.local.side_effect = fail_late
        self.cloud.side_effect = fail_online
        async with self.gateway():
            pending = asyncio.create_task(self.post())
            await self.wait(self.sent)
            self.release.set()
            response = await pending
            self.assertEqual(response.status_code, 503)
            self.assertNotIn('test-secret', response.text)
        self.cloud.assert_called_once_with(FIRST)
        self.assertNotIn('test-secret', self.out.getvalue())
