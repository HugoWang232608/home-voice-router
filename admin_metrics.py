"""管理后台的只读指标。仅导出固定标签、数字和时间，不返回原始日志。"""
from datetime import datetime
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time

from configuration import DATA_DIR


LSOF = "/usr/sbin/lsof" if sys.platform == "darwin" else "/usr/bin/lsof"
LOGS = Path(os.getenv("HOME_VOICE_ROUTER_LOG_DIR") or DATA_DIR / "logs")
CTL = os.getenv("HOME_VOICE_ROUTER_CTL", "")
if not os.path.isabs(CTL):
    CTL = None
TAIL_BYTES = 1024 * 1024
MAX_ROWS = 1500
ROUTES = {
    "local", "local_time", "music", "home", "chat", "web", "sensor", "overview", "native", "native_result",
    "schedule_list", "schedule_cancel", "schedule_create", "schedule_blocked",
    "relative", "followup", "memory", "memory_save", "memory_get", "memory_list",
    "memory_apply", "memory_clear", "memory_forget", "busy",
}
OUTCOMES = {"ok", "verified", "sent", "unconfirmed", "failed", "partial", "unavailable", "timeout",
            "empty", "blocked", "pending", "busy", "queued", "cancelled", "unknown", "disabled"}
STAGES = {"search", "fetch", "model", "read", "write", "readback", "scope", "storage", "scheduler", "admission"}
NUMBERS = ("ms", "llm", "ha", "web", "tools", "entities", "model_calls",
           "search_calls", "fetch_calls", "search_ms", "fetch_ms")
STATUSES = {"ok", "Invalid", "TimeoutError", "ReadTimeout", "HTTPStatusError", "Failure",
            "ConnectError", "ConnectTimeout", "ValueError", "TypeError", "KeyError"}
STAMP = r"(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}) "
ROUTER = re.compile(
    STAMP + r"ROUTER_TIMING route=(?P<route>[a-z_]{1,32}) tools=(?P<tools>[0-9]{1,5}) entities=(?P<entities>[0-9]{1,6}) "
    # 旧版仅联网请求记录模型次数。出现 path 时必须有完整的联网计数。
    r"(?:(?:path=(?P<path>normal|direct|cache|timeout) )?model_calls=(?P<model_calls>[0-9]{1,4}) "
    r"(?(path)search_calls=(?P<search_calls>[0-9]{1,4}) fetch_calls=(?P<fetch_calls>[0-9]{1,4}) "
    r"search_ms=(?P<search_ms>[0-9]{1,9}) fetch_ms=(?P<fetch_ms>[0-9]{1,9}) ))?"
    r"llm_ms=(?P<llm>[0-9]{1,9}) ha_ms=(?P<ha>[0-9]{1,9}) web_ms=(?P<web>[0-9]{1,9}) "
    r"total_ms=(?P<ms>[0-9]{1,9}) status=(?P<status>[A-Za-z]{1,40})"
    r"(?: outcome=(?P<outcome>[A-Za-z_]{1,32})(?: stage=(?P<stage>[A-Za-z_]{1,32}))?)?")
ASR = re.compile(
    STAMP + r"ASR_TIMING status=(?P<status>[1-5][0-9]{2}) total_ms=(?P<ms>[0-9]{1,9})"
    r"(?: provider=(?P<provider>local|cloud|deepseek|none)"
    r"(?: audio_ms=(?P<audio_ms>[1-9][0-9]{0,4}) fallback=(?P<fallback>[01])"
    r"(?: slow=(?P<slow>1|failed))?)?)?")
JOB = re.compile(STAMP + r"SCHEDULE_RUN id=(?P<id>[1-9][0-9]{0,14}) status=(?P<status>[A-Za-z]{1,40})")


def _tail(path):
    """不跟随软链接，跳过截断的半行及不完整的 UTF-8。"""
    try:
        if path.parent.is_symlink():
            return
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            meta = os.fstat(fd)
            if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1:
                return
            offset = max(0, meta.st_size - TAIL_BYTES)
            data = os.pread(fd, TAIL_BYTES, offset)
        finally:
            os.close(fd)
    except OSError:
        return
    if offset:
        data = data.partition(b"\n")[2]
    for raw in reversed(data.split(b"\n")):
        if 1 <= len(raw) <= 512 and raw.isascii():
            yield raw.decode("ascii").removesuffix("\r")


def metrics(log_dir=LOGS):
    now = int(time.time())
    rows = {"router": [], "asr": [], "jobs": []}
    for name in ("router", "asr"):
        for suffix in ("", ".1"):
            for line in _tail(Path(log_dir) / f"{name}.log{suffix}"):
                m = ASR.fullmatch(line) if name == "asr" else ROUTER.fullmatch(line) or JOB.fullmatch(line)
                if not m:
                    continue
                try:
                    # 计时日志由同一台主机上的 time.strftime 按本地时区生成。
                    ts = int(datetime.fromisoformat(m["date"]).timestamp())
                except (ValueError, OSError, OverflowError):
                    continue
                if not 0 <= now - ts <= 7 * 86400:
                    continue
                status = m["status"]
                if m.re is ASR:
                    row = dict(ts=ts, ms=int(m["ms"]), status=status)
                    # 旧日志可能只有总耗时或引擎名，不能据此推算音频时长或费用。
                    if status == "200" and m["provider"] not in (None, "none"):
                        row["provider"] = m["provider"]
                        if m["audio_ms"] is not None and int(m["audio_ms"]) <= 25000:
                            row.update(audio_ms=int(m["audio_ms"]), fallback=m["fallback"] == "1")
                            if m["slow"] and m["provider"] in ("local", "deepseek"):
                                row["slow"] = m["slow"]
                    rows["asr"].append(row)
                    continue
                if m.re is JOB:
                    if status not in {"verified", "missed"} | (STATUSES - {"ok"}):
                        status = "error"
                    rows["jobs"].append(dict(ts=ts, id=int(m["id"]), status=status))
                    continue
                row = dict(ts=ts, route=m["route"] if m["route"] in ROUTES else "other",
                           path=m["path"] or "", status=status if status in STATUSES else "error")
                row.update({key: int(m[key]) for key in NUMBERS if m[key] is not None})
                if m["outcome"]:
                    row["outcome"] = m["outcome"] if m["outcome"] in OUTCOMES else "unknown"
                if m["stage"] in STAGES:
                    row["stage"] = m["stage"]
                rows["router"].append(row)
    return {name: sorted(items, key=lambda row: row["ts"], reverse=True)[:MAX_ROWS]
            for name, items in rows.items()}


def _listeners(rows):
    """没有管理脚本时只查看当前用户的监听端口，不向服务发请求。"""
    for row in rows:
        try:
            result = subprocess.run([LSOF, "-nP", "-a", "-u", str(os.getuid()),
                                     f"-iTCP:{row['port']}", "-sTCP:LISTEN", "-Fpn"],
                                    capture_output=True, text=True, timeout=3, check=False)
        except (OSError, subprocess.TimeoutExpired, UnicodeError):
            continue
        if result.returncode == 1 and not result.stderr and not result.stdout:
            row["online"] = False
        elif result.returncode == 0:
            pids = re.findall(r"^p([1-9][0-9]{0,8})$", result.stdout, re.M)
            addresses = re.findall(r"^n([0-9.]+):[0-9]+$", result.stdout, re.M)
            expected = os.getenv("HOME_VOICE_ROUTER_BIND", "127.0.0.1")
            if len(pids) == 1 and addresses and (row["key"] == "asr" or expected in addresses):
                row.update(online=True, pid=int(pids[0]))
    return rows


def services():
    """用受管服务的 PID 与监听端口核对，区分离线和无法查询。"""
    rows = [dict(key=key, port=port, online=None, pid=None)
            for key, port in (("router", 8770), ("asr", 8769))]
    if not CTL:
        return _listeners(rows)
    try:
        result = subprocess.run([str(CTL), "status"], capture_output=True, text=True,
                                timeout=4, check=False)
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        return rows
    if result.returncode not in (0, 1):
        return rows
    for row in rows:
        pattern = (rf"^{row['key']} +[0-9.]{{7,15}}:{row['port']}  "
                   r"(?:已监听，PID ([1-9][0-9]{0,8})|(?:未加载|等待启动或重试)(?:，端口由其他进程占用，PID [0-9,]+)?)$")
        if match := re.search(pattern, result.stdout, re.M):
            row["online"] = bool(match[1])
            row["pid"] = int(match[1]) if match[1] else None
    return rows
