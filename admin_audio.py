"""仅接受录音面板输出的短 WAV，不读取文件名，不向 Router 提交转写结果。"""
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
from threading import Lock

from configuration import Invalid

ASR = Path(__file__).resolve().parent / "asr"
MAX_BYTES = 44 + 15 * 32000
LOCK = Lock()


def duration(raw):
    size = len(raw) - 44
    if not 8000 <= size <= MAX_BYTES - 44 or size % 2:
        raise Invalid("请选择 0.25 至 15 秒的语音。")
    # Only the browser's canonical PCM header is accepted. No extra chunks or file metadata.
    header = struct.pack("<4sI8sIHHIIHH4sI", b"RIFF", size + 36, b"WAVEfmt ", 16,
                         1, 1, 16000, 32000, 2, 16, b"data", size)
    if raw[:44] != header:
        raise Invalid("音频格式不正确，请重新录音或选择文件。")
    samples = memoryview(raw)[44:].cast("h")
    if max(samples) - min(samples) < 16:
        raise Invalid("没有听到声音，请重新录制。")
    return (size + 31) // 32


def recognize(raw, compare):
    audio_ms = duration(raw)
    # One disposable process. No module state, model or transcript retained in the console.
    if not LOCK.acquire(blocking=False):
        raise Invalid("另一段录音正在测试，请稍后再试。")
    try:
        with tempfile.TemporaryDirectory(prefix="xiaoai-test-") as work:
            proc = subprocess.run(
                [sys.executable, "-B", str(ASR / "compare.py"), "both" if compare else "local"],
                cwd=ASR, input=raw, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                timeout=50, check=True, env={**os.environ, "TMPDIR": work, "HF_HUB_OFFLINE": "1"})
        rows = json.loads(proc.stdout)
        expected = ["local", "deepseek"] if compare else ["local"]
        if [r["provider"] for r in rows] != expected:
            raise ValueError
        return {"audio_ms": audio_ms, "results": rows}
    except subprocess.TimeoutExpired:
        raise Invalid("识别测试超时，请稍后重试。") from None
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
        raise Invalid("未能完成测试，请检查语音识别组件。") from None
    finally:
        LOCK.release()
