"""Test a single validated browser clip in a short-lived process. No service or device calls."""
from contextlib import redirect_stdout
import json
import sys
import time

import server


def sample(provider, audio):
    engine = None
    try:
        start = time.perf_counter()
        if provider == 'local':
            engine = server.Local(server.read_config()['local']['model'])
            engine.load()
        elif provider == 'deepseek':
            engine = server.DeepSeek()
        else:
            raise ValueError
        ready = time.perf_counter()
        text = engine(audio)
        elapsed = time.perf_counter() - ready
        return dict(provider=provider, text=server.speech_text(text)[:1000],
                    ms=round(elapsed * 1000), init_ms=round((ready - start) * 1000))
    except Exception:
        message = '本地模型暂不可用，请检查模型缓存。' if provider == 'local' else 'DeepSeek 识别失败，请检查网络、密钥和账户状态。'
        return dict(provider=provider, error=message)
    finally:
        if provider == 'deepseek' and engine is not None:
            engine.close()


if __name__ == '__main__':
    if sys.argv[1:] not in (['local'], ['both']):
        raise SystemExit(2)
    with redirect_stdout(sys.stderr):
        audio, ms = server.validated_wav(sys.stdin.buffer.read(480045))
        if not 250 <= ms <= 15000:
            raise SystemExit(2)
        rows = [sample('local', audio)]
        if sys.argv[1] == 'both':
            rows.append(sample('deepseek', audio))
    print(json.dumps(rows))
