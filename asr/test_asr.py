"""Offline tests. No real model, network socket, audio recording or HA."""
import io
import unittest
import wave
from unittest.mock import Mock, patch
import httpx
from server import Cloud, Router, create_app


def clip(rate=16000):
    buf = io.BytesIO()
    with wave.open(buf, 'wb') as f:
        f.setparams((1, 2, rate, 0, 'NONE', ''))
        f.writeframes(bytes(3200))
    return buf.getvalue()


class TestRouter(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.cfg = dict(provider='local', fallback=False, local={'model':'demo'}, cloud={})
        self.local = Mock(return_value='打开挂灯')
        self.cloud = Mock(return_value='云端结果')
        self.lf = Mock(return_value=self.local)
        self.cf = Mock(return_value=self.cloud)

    async def post(self, wav=None, key='t', **params):
        self.cfg.update(params)
        app = create_app(Router(self.cfg, self.lf, self.cf), 't')
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                         base_url='http://test') as client:
                return await client.post('/v1/audio/transcriptions',
                    headers={'Authorization':'Bearer '+key},
                    files={'file':('speech.wav', clip() if wav is None else wav,'audio/wav')},
                    data={'model':'cloud','language':'zh'})

    async def test_local_by_default_even_if_request_asks_for_cloud(self):
        r = await self.post()
        self.assertEqual(r.json(), {'text':'打开挂灯'})
        self.assertEqual(r.headers['X-ASR-Provider'], 'local')
        self.cf.assert_not_called()

    async def test_local_error_stays_local(self):
        self.local.side_effect = RuntimeError()
        self.assertEqual((await self.post()).status_code, 503)
        self.cf.assert_not_called()

    async def test_load_failure_stays_local(self):
        self.local.load.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            await self.post()
        self.cf.assert_not_called()

    async def test_silence(self):
        self.local.return_value = ''
        self.assertEqual((await self.post(fallback=True)).json(), {'text':''})
        self.cloud.assert_not_called()

    async def test_bad_file(self):
        for audio in (b'bad', clip(8000), clip()[:-1]):
            self.assertEqual((await self.post(audio, fallback=True)).status_code, 400)
        self.cloud.assert_not_called()
        self.local.assert_not_called()

    async def test_cloud(self):
        r = await self.post(provider='cloud')
        self.assertEqual(r.json(), {'text':'云端结果'})
        self.lf.assert_not_called()

    async def test_fallback_enabled(self):
        self.local.side_effect = RuntimeError()
        self.assertEqual((await self.post(fallback=True)).headers['X-ASR-Provider'], 'cloud')
        self.cloud.assert_called_once()

    async def test_invalid_token(self):
        self.assertEqual((await self.post(key='wrong')).status_code, 401)
        self.local.assert_not_called()

    async def test_invalid_config(self):
        with self.assertRaises(ValueError):
            await self.post(fallback='false')
        self.cf.assert_not_called()

    def test_cloud_request(self):
        with patch.dict('os.environ', {'DASHSCOPE_API_KEY':'fake'}), patch('httpx.Client') as cli:
            c = Cloud({'workspace_id':'demo', 'model':'qwen3-asr-flash'})
            post = cli.return_value.__enter__.return_value.post
            post.return_value.json.return_value = {'choices':[{'message':{'content':' 你好 '}}]}
            self.assertEqual(c(clip()), '你好')
            self.assertTrue(post.call_args.args[0].endswith('/compatible-mode/v1/chat/completions'))
            item = post.call_args.kwargs['json']['messages'][0]['content'][0]
            self.assertTrue(item['input_audio']['data'].startswith('data:audio/wav;base64,'))


if __name__ == '__main__':
    unittest.main()
