"""XiaoAI HTTP ASR gateway. One speaker, one serial MLX worker."""
import asyncio
import base64
import io
import ipaddress
import json
import os
import re
import secrets
import stat
import struct
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Request, UploadFile, File

ROOT = Path(__file__).resolve().parent
ROUTER_STORE = Path.home() / '.config' / 'home-voice-router' / 'settings.json'
TOKEN_FILE = Path.home() / '.local/share/home-voice-router/asr.token'
MAX_BODY = 1024 * 1024
MAX_SECONDS = 25
SLOW_SECONDS = 1.5
IDLE_SECONDS = 15 * 60


def read_config():
    import yaml
    try:
        return yaml.safe_load((ROOT / 'config.yaml').read_text(encoding='utf-8'))['asr']
    except FileNotFoundError:
        raise SystemExit('请先将 asr/config.example.yaml 复制为 asr/config.yaml 并核对识别模式。') from None


def listener():
    """Read the ASR token independently from the Router API token."""
    host = os.getenv('XIAOAI_BIND', '127.0.0.1')
    addr = ipaddress.IPv4Address(host)
    if not addr.is_loopback and not any(addr in ipaddress.IPv4Network(cidr) for cidr in
                                       ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16')):
        raise SystemExit('请指定本机回环地址或局域网 IPv4 地址。')
    token = os.getenv('XIAOAI_TOKEN', '').strip()
    if not token:
        try:
            fd = os.open(TOKEN_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as source:
                meta = os.fstat(fd)
                if (not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid()
                        or meta.st_nlink != 1 or meta.st_mode & 0o077 or meta.st_size > 514):
                    raise SystemExit('请核对 asr.token 的所有者、大小和权限。')
                token = source.read(515).decode('ascii').strip()
                if not token:
                    raise SystemExit('asr.token 不能为空。')
        except FileNotFoundError:
            pass
        except (OSError, UnicodeError):
            raise SystemExit('无法读取私有的 asr.token 文件。') from None
    if (token or not addr.is_loopback) and not re.fullmatch('[!-~]{32,512}', token):
        raise SystemExit('请配置 32 至 512 个可见 ASCII 字符的 XIAOAI_TOKEN 或 asr.token。')
    return host, token


def validated_wav(raw):
    """Validate XiaoAI's 16 kHz mono PCM16. Strip non-audio metadata."""
    try:
        with wave.open(io.BytesIO(raw), 'rb') as source:
            n = source.getnframes()
            if (source.getframerate(), source.getsampwidth(), source.getnchannels()) != (16000, 2, 1):
                raise ValueError
            if not 0 < n <= MAX_SECONDS * 16000:
                raise ValueError
            pcm = source.readframes(n)
            if len(pcm) != n * 2:
                raise ValueError
    except (EOFError, wave.Error, ValueError, struct.error, OSError):
        raise HTTPException(400, 'Expected 16 kHz mono PCM16 WAV, up to 25 s') from None
    out = io.BytesIO()
    with wave.open(out, 'wb') as dst:
        dst.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        dst.writeframes(pcm)
    # 16 samples per ms. Round up so e.g. 16001 samples count as >1 second.
    return out.getvalue(), (n + 15) // 16


def wav_only(raw):
    return validated_wav(raw)[0]


class Local:
    def __init__(self, name):
        self.name = name
        self.model = None

    def load(self):
        # Model files must already be present in the local HF cache.
        os.environ['HF_HUB_OFFLINE'] = '1'
        from mlx_audio.stt import load
        self.model = load(self.name)

    def __call__(self, audio):
        if self.model is None:
            raise RuntimeError('MLX model not loaded')
        import numpy as np
        # Both gateways pass canonical mono 16 kHz PCM from validated_wav.
        with wave.open(io.BytesIO(audio), 'rb') as source:
            frames = source.readframes(source.getnframes())
        samples = np.frombuffer(frames, dtype='<i2').astype(np.float32) / 32768.0
        limit = max(48, 16 + (len(samples)*12 + 15999)//16000)
        result = self.model.generate(samples, language='Chinese', max_tokens=limit)
        if result.generation_tokens >= limit:
            # Never send a truncated prefix to home automation, nor retry it as a failure.
            print('ASR_INCOMPLETE token_limit', flush=True)
            return ''
        return result.text.strip()

    def warm(self):
        import numpy as np
        self.model.generate(np.zeros(16000, dtype=np.float32), language='Chinese', max_tokens=2)


class Cloud:
    def __init__(self, config):
        workspace = config['workspace_id'].strip()
        self.key = os.getenv('DASHSCOPE_API_KEY', '').strip()
        if not self.key or not re.fullmatch('[A-Za-z0-9-]{1,63}', workspace):
            raise ValueError('请设置北京地域 workspace_id 和 DASHSCOPE_API_KEY')
        self.url = (f'https://{workspace}.cn-beijing.maas.aliyuncs.com'
                    '/compatible-mode/v1/chat/completions')
        self.model = config['model']

    def __call__(self, audio):
        uri = 'data:audio/wav;base64,' + base64.b64encode(audio).decode('ascii')
        item = {'type': 'input_audio', 'input_audio': {'data': uri}}
        body = {'model': self.model, 'stream': False, 'asr_options': {'language': 'zh'},
                'messages': [{'role': 'user', 'content': [item]}]}
        headers = {'Authorization': 'Bearer ' + self.key}
        with httpx.Client(timeout=12, follow_redirects=False, trust_env=False) as client:
            r = client.post(self.url, json=body, headers=headers)
            r.raise_for_status()
            return r.json()['choices'][0]['message']['content'].strip()


def deepseek_key():
    """Only read private settings when an explicitly selected backend needs them."""
    key = os.getenv('DEEPSEEK_API_KEY', '').strip()
    if not key:
        try:
            info = ROUTER_STORE.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError('请核对 Router 私有配置的所有者和文件权限。')
            obj = json.loads(ROUTER_STORE.read_text(encoding='utf-8'))
            key = obj.get('deepseek_key') if isinstance(obj, dict) else None
        except (OSError, json.JSONDecodeError, UnicodeError):
            raise ValueError('请配置 DEEPSEEK_API_KEY 或使用 Router 私有配置。') from None
    if not isinstance(key, str) or not re.fullmatch(r'[!-~]+', key.strip()):
        raise ValueError('缺少有效的 DeepSeek API Key。')
    return key.strip()


class DeepSeek:
    """DeepSeek file ASR. Only the validated PCM WAV is sent to this endpoint."""
    def __init__(self, transport=None):
        self.client = httpx.Client(
            headers={'Authorization': 'Bearer ' + deepseek_key()},
            timeout=httpx.Timeout(8, connect=3), follow_redirects=False, trust_env=False,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1, keepalive_expiry=30),
            transport=transport)

    def __call__(self, audio):
        response = self.client.post('https://api.deepseek.com/v1/tools/asr',
                                    files={'file': ('speech.wav', audio, 'audio/wav')})
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get('text'), str):
            raise ValueError('DeepSeek ASR 响应格式异常。')
        return data['text'].strip()

    def close(self):
        self.client.close()


class Router:
    def __init__(self, cfg, local_factory=Local, cloud_factory=Cloud, deepseek_factory=DeepSeek):
        self.provider = cfg['provider']
        self.fallback = cfg.get('fallback', False)
        if self.provider not in ('local', 'cloud', 'deepseek') or type(self.fallback) is not bool:
            raise ValueError('provider 仅支持 local/cloud/deepseek，fallback 必须是布尔值')
        if self.provider == 'cloud' and self.fallback:
            raise ValueError('cloud 模式请将 fallback 设为 false')
        self.secondary = None
        if self.fallback:
            if self.provider == 'local':
                # Preserve the previous local -> DashScope default for existing configs.
                self.secondary = cfg.get('fallback_provider', 'cloud')
                if self.secondary not in ('cloud', 'deepseek'):
                    raise ValueError('本地识别的 fallback_provider 仅支持 cloud/deepseek')
            else:
                self.secondary = 'local'
        self.slow_fallback = cfg.get('slow_fallback', False)
        if type(self.slow_fallback) is not bool or (
                self.slow_fallback and (self.provider, self.secondary) != ('local', 'deepseek')):
            raise ValueError('慢请求回退需要本地优先并启用 DeepSeek 备用。')
        selected = (self.provider, self.secondary)
        self.local = local_factory(cfg['local']['model']) if 'local' in selected else None
        self.cloud = cloud_factory(cfg['cloud']) if 'cloud' in selected else None
        self.deepseek = deepseek_factory() if 'deepseek' in selected else None
        self.ready = False

    def start(self):
        if self.local is not None:
            try:
                self.local.load()
                self.ready = True
            except Exception as exc:
                if not self.fallback:
                    raise
                print('本地模型加载失败，本次运行只能使用已启用的在线识别。', type(exc).__name__, flush=True)

    def close(self):
        if self.deepseek is not None:
            self.deepseek.close()

    def transcribe(self, audio, *, measure=None):
        def invoke(name, engine):
            return measure(name, engine, audio) if measure else engine(audio)

        engines = {'local': self.local if self.ready else None,
                   'cloud': self.cloud, 'deepseek': self.deepseek}
        primary = engines[self.provider]
        backup = engines.get(self.secondary)
        if primary is not None:
            try:
                # A successful empty result is final, including when fallback is enabled.
                return invoke(self.provider, primary), self.provider
            except Exception as exc:
                if backup is None:
                    raise
                print('ASR 回退', self.provider, self.secondary, type(exc).__name__, flush=True)
        if backup is None:
            raise RuntimeError('No available recognizer')
        return invoke(self.secondary, backup), self.secondary


def speech_text(text):
    # Empty ASR ends this OH2P session silently. Don't drop arbitrary short commands.
    utterance = re.sub(r"[\s，,。.!！?？、…~～；;：:]", "", text)
    if not utterance or re.fullmatch(r"[嗯啊哦噢唔呃哎呀哈]{1,4}", utterance):
        text = ""
    return text


class EngineTiming:
    """One executor job. Capture only timings in the worker, emit on the event loop."""
    def __init__(self, request_id, start, provider):
        self.request_id = request_id
        self.start = start
        self.provider = provider
        self.attempts = []
        self.queued = time.monotonic()

    def call(self, provider, engine, audio):
        started = time.monotonic()
        status = 'error'
        try:
            result = engine(audio)
            status = 'ok'
            return result
        finally:
            ended = time.monotonic()
            # A serial fallback runs in the same worker without re-entering the queue.
            wait = 0 if self.attempts else round((started - self.queued) * 1000)
            self.attempts.append((provider, status, wait, round((ended - started) * 1000),
                                  round((ended - self.start) * 1000)))

    def report(self, future):
        if future.cancelled():
            # Cancelled while queued. No engine ran and no audio was sent by this job.
            now = time.monotonic()
            print(time.strftime('%F %T'), 'ASR_ENGINE', f'req={self.request_id} engine={self.provider}'
                  f' status=cancelled queue_ms={round((now - self.queued) * 1000)}'
                  f' end_ms={round((now - self.start) * 1000)}', flush=True)
            return
        for provider, status, wait, duration, end in self.attempts:
            print(time.strftime('%F %T'), 'ASR_ENGINE', f'req={self.request_id} engine={provider}'
                  f' status={status} queue_ms={wait} run_ms={duration} end_ms={end}', flush=True)


class Recognition:
    """One MLX thread. The optional network worker never dispatches home actions."""
    def __init__(self, router, worker, network):
        self.router = router
        self.worker = worker
        self.network = network
        self.lock = asyncio.Lock()
        self.pending = set()
        self.last_use = self.last_warm = time.monotonic()
        self.last_successful_warm = None
        self.requests = 0
        self.warming = False
        self.wake = asyncio.Event()

    @property
    def busy(self):
        return self.lock.locked() or self.warming or bool(self.pending)

    async def warm(self, reason):
        self.warming = True
        start = time.monotonic()
        status = 'ok'
        try:
            # No recording, online provider, fallback or HTTP request in this path.
            await asyncio.get_running_loop().run_in_executor(self.worker, self.router.local.warm)
        except Exception as exc:
            status = type(exc).__name__
        finally:
            self.warming = False
            self.last_warm = time.monotonic()
            if status == 'ok':
                self.last_successful_warm = self.last_warm
            elapsed = round((self.last_warm - start) * 1000)
            print(time.strftime('%F %T'), 'ASR_WARM', f'reason={reason} ms={elapsed} status={status}', flush=True)

    async def keep_warm(self):
        while True:
            self.wake.clear()
            delay = IDLE_SECONDS - (time.monotonic() - max(self.last_use, self.last_warm))
            if delay > 0 or self.busy:
                try:
                    await asyncio.wait_for(self.wake.wait(), delay if delay > 0 else 1.0)
                except asyncio.TimeoutError:
                    pass
                continue
            await self.warm('idle')

    def completed(self, future):
        self.pending.discard(future)
        if not future.cancelled():
            future.exception()  # discard a late error without a second fallback
        self.wake.set()

    def submit(self, executor, audio, state, provider=None):
        timing = EngineTiming(state.request_id, state.recognition_start, provider or self.router.provider)
        if provider is None:
            job = executor.submit(self.router.transcribe, audio, measure=timing.call)
        else:
            engine = self.router.local if provider == 'local' else self.router.deepseek
            job = executor.submit(timing.call, provider, engine, audio)
        future = asyncio.wrap_future(job)
        self.pending.add(future)
        future.add_done_callback(self.completed)
        future.add_done_callback(timing.report)
        return job, future

    async def race(self, audio, state):
        """Use only the first successful result. Silence is a valid response."""
        # Never call router.transcribe here: a late exception would retry the cloud twice.
        local_job, local = self.submit(self.worker, audio, state, 'local')
        remote_job = None
        try:
            await asyncio.wait([local], timeout=SLOW_SECONDS)
            if local_job.done():
                if local_job.exception() is None:
                    return local_job.result(), 'local'
                state.reason = 'error'
            else:
                state.reason = 'slow'
            # A slow utterance needs only one online attempt, even if MLX subsequently fails.
            completed = asyncio.Queue()
            local.add_done_callback(completed.put_nowait)
            remote_job, remote = self.submit(self.network, audio, state, 'deepseek')
            remote.add_done_callback(completed.put_nowait)
            # Keep completion order even if both callbacks arrive in the same event-loop turn.
            for _ in range(2):
                future = await completed.get()
                if future.exception() is not None:
                    continue
                if future is remote:
                    return future.result(), 'deepseek'
                if remote_job.done() and remote_job.exception() is not None:
                    state.reason = 'online_error'
                return future.result(), 'local'
            raise RuntimeError('ASR providers unavailable')
        finally:
            # Cancel work still queued behind an older utterance. A running MLX call cannot be
            # interrupted; it stays on its serial thread, isolated from the next response.
            local_job.cancel()
            if remote_job is not None and remote_job.cancel():
                state.reason = 'cancelled'

    async def transcribe(self, audio, state):
        state.request_id = secrets.token_hex(8)
        start = state.recognition_start = time.monotonic()
        self.requests += 1
        first = int(self.requests == 1)
        warming = int(self.warming)
        warm_age = 'na' if self.last_successful_warm is None else round(start - self.last_successful_warm)
        state.reason = 'normal'
        idle = round(start - self.last_use)
        provider = 'none'
        try:
            if self.router.slow_fallback and self.router.ready:
                text, provider = await self.race(audio, state)
            else:
                _, future = self.submit(self.worker, audio, state)
                text, provider = await asyncio.shield(future)
            return text, provider
        finally:
            self.last_use = time.monotonic()
            self.wake.set()
            elapsed = round(1000 * (self.last_use - start))
            receive = round(1000 * (start - state.arrived))
            print(time.strftime('%F %T'), 'ASR_DETAIL', f'idle_s={idle} receive_ms={receive}'
                  f' recognize_ms={elapsed} trigger={state.reason} result={provider}'
                  f' req={state.request_id} audio_ms={state.audio_ms} first={first}'
                  f' warm_age_s={warm_age} warming={warming}', flush=True)


def local_history():
    """Use the sibling Router's private store when installed. Standalone ASR stays usable."""
    import importlib.util
    path = ROOT.parent / "voice_history.py"
    if not path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("voice_history", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.History()
    except Exception as exc:
        print('ASR_HISTORY_ERROR', type(exc).__name__, flush=True)
        return None


def create_app(router, token='', *, history=None):
    @asynccontextmanager
    async def lifespan(app):
        with (ThreadPoolExecutor(max_workers=1, thread_name_prefix='asr') as worker,
              ThreadPoolExecutor(max_workers=1, thread_name_prefix='asr-online') as network):
            engine = app.state.engine = Recognition(router, worker, network)
            loop = asyncio.get_running_loop()
            warmer = None
            try:
                await loop.run_in_executor(worker, router.start)
                if router.ready and router.provider == 'local' and isinstance(router.local, Local):
                    await engine.warm('start')
                    warmer = asyncio.create_task(engine.keep_warm())
                engine.last_use = time.monotonic()
                print(f'ASR 就绪 | provider={router.provider} | fallback={router.fallback}'
                      f' | slow_fallback={router.slow_fallback}', flush=True)
                yield
            finally:
                if warmer:
                    warmer.cancel()
                    with suppress(asyncio.CancelledError):
                        await warmer
                if engine.pending:
                    await asyncio.gather(*list(engine.pending), return_exceptions=True)
                await loop.run_in_executor(worker, router.close)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware('http')
    async def guard(request: Request, call_next):
        from fastapi.responses import JSONResponse
        hdr = request.headers
        if 'origin' in hdr:
            return JSONResponse({'detail': 'No browser requests'}, status_code=403)
        if token and not secrets.compare_digest(hdr.get('authorization', '').encode(),
                                               ('Bearer ' + token).encode()):
            return JSONResponse({'detail': 'Unauthorized'}, status_code=401)
        if request.method == 'POST':
            size = hdr.get('content-length', '')
            if ('transfer-encoding' in hdr or not re.fullmatch('[0-9]{1,8}', size)
                    or not 0 < int(size) <= MAX_BODY):
                return JSONResponse({'detail': 'Expected a bounded multipart body'}, status_code=413)
        if request.method != 'POST' or request.url.path != '/v1/audio/transcriptions':
            return await call_next(request)
        request.state.arrived = time.monotonic()
        request.state.wall_start = time.time()
        started = time.perf_counter()
        status = 500
        usage = 'provider=none'
        try:
            response = await call_next(request)
            status = response.status_code
            source = response.headers.get('X-ASR-Provider')
            audio_ms = getattr(request.state, 'audio_ms', None)
            if status == 200 and source in ('local', 'cloud', 'deepseek') and audio_ms is not None:
                usage = f'provider={source} audio_ms={audio_ms} fallback={int(source != router.provider)}'
                if getattr(request.state, 'reason', '') in ('slow', 'online_error'):
                    usage += ' slow=1' if request.state.reason == 'slow' else ' slow=failed'
            return response
        finally:
            elapsed = round((time.perf_counter() - started) * 1000)
            print(time.strftime('%F %T'), 'ASR_TIMING', f'status={status} total_ms={elapsed} {usage}', flush=True)

    @app.get('/health')
    async def health():
        return {'provider': router.provider, 'fallback': router.fallback, 'local_ready': router.ready,
                'fallback_provider': router.secondary, 'busy': app.state.engine.busy,
                **({'slow_fallback': True} if router.slow_fallback else {})}

    @app.post('/v1/audio/transcriptions')
    async def recognize(request: Request, file: UploadFile = File(...)):
        audio, request.state.audio_ms = validated_wav(await file.read(MAX_BODY + 1))
        if app.state.engine.lock.locked():
            raise HTTPException(429, 'ASR busy')
        async with app.state.engine.lock:
            try:
                text, provider = await app.state.engine.transcribe(audio, request.state)
            except Exception as exc:
                print('ASR 请求失败', type(exc).__name__, flush=True)
                text, provider = '', None
            delivered = speech_text(text)
            if history is not None:
                # Write only the chosen result, before the speaker can forward it to Router.
                try:
                    elapsed = round((time.monotonic() - request.state.arrived)*1000)
                    await asyncio.wait_for(asyncio.to_thread(
                        history.heard, request.client.host if request.client else '',
                        text, delivered, provider, elapsed, started=request.state.wall_start,
                        turn_id=request.headers.get("x-xiaoai-turn"),
                        slow=request.state.reason in ('slow', 'online_error'),
                        fallback=provider is not None and provider != router.provider), 0.15)
                except Exception as exc:
                    print('ASR_HISTORY_ERROR', type(exc).__name__, flush=True)
            if provider is None:
                raise HTTPException(503, 'ASR unavailable')
        from fastapi.responses import JSONResponse
        return JSONResponse({'text': delivered}, headers={'X-ASR-Provider': provider})

    return app


if __name__ == '__main__':
    import uvicorn
    host, token = listener()
    uvicorn.run(create_app(Router(read_config()), token, history=local_history()), host=host, port=8769,
                access_log=False, proxy_headers=False)
