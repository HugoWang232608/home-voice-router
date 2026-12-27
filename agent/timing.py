"""每个 HTTP 请求独立计时。status 表示处理状态，outcome 表示实际结果。"""
import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import time

import httpx

from configuration import Invalid


@dataclass
class Timing:
    route: str = "local"
    tools: int = 0
    entities: int = 0
    search: int = 0
    fetch: int = 0
    model: int = 0
    web_path: str = "normal"
    search_ms: int = 0
    fetch_ms: int = 0
    elapsed: dict = field(default_factory=lambda: dict(llm=0.0, ha=0.0, web=0.0))
    outcome: str = "ok"
    stage: str = ""


active = ContextVar("request_timing", default=None)


def mark(outcome, stage=""):
    """仅传入固定代码，不使用问题、回答或异常文本。"""
    stats = active.get()
    if stats is not None:
        stats.outcome, stats.stage = outcome, stage


def mark_timeout():
    stats = active.get()
    if stats is not None and stats.outcome != "unconfirmed":
        mark("timeout", stats.stage)


def finish_web_tools(results):
    """多个工具中有可用资料也有失败或空结果时，保留出错环节。"""
    stats = active.get()
    if stats is not None and stats.outcome != "ok":
        if any(row.get("results") or (row.get("content") or "").strip() for row in results):
            mark("partial", stats.stage)


@contextmanager
def trace():
    stats = Timing()
    token = active.set(stats)
    start = time.perf_counter()
    status = "ok"
    try:
        yield
    except asyncio.CancelledError:
        if stats.outcome != "unconfirmed":
            mark("cancelled")
        raise
    except Exception as exc:
        status = type(exc).__name__
        if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
            mark_timeout()
        elif isinstance(exc, Invalid):
            if stats.outcome == "ok":
                mark("blocked")
        else:
            mark("failed", stats.stage)
        raise
    finally:
        active.reset(token)
        total = round((time.perf_counter() - start) * 1000)
        stages = " ".join(f"{name}_ms={round(value * 1000)}" for name, value in stats.elapsed.items())
        calls = f"model_calls={stats.model}"
        if stats.route == "web":
            calls = (f"path={stats.web_path} {calls} search_calls={stats.search} "
                     f"fetch_calls={stats.fetch} search_ms={stats.search_ms} fetch_ms={stats.fetch_ms}")
        outcome = f"outcome={stats.outcome}" + (f" stage={stats.stage}" if stats.stage else "")
        print(time.strftime("%F %T"), "ROUTER_TIMING", f"route={stats.route} tools={stats.tools}",
              f"entities={stats.entities}", calls, stages, f"total_ms={total} status={status}", outcome, flush=True)


def select(route, tools=0, entities=0):
    stats = active.get()
    if stats is not None:
        stats.route, stats.tools, stats.entities = route, tools, entities


def web_path(path):
    stats = active.get()
    if stats is not None:
        stats.web_path = path


def measure(stage):
    def decorate(function):
        @wraps(function)
        async def timed(*args, **kwargs):
            stats = active.get()
            if stats is None:
                return await function(*args, **kwargs)
            start = time.perf_counter()
            try:
                return await function(*args, **kwargs)
            except (Exception, asyncio.CancelledError):
                if stage != "ha":
                    stats.stage = "model" if stage == "llm" else stage
                raise
            finally:
                duration = time.perf_counter() - start
                if stage in ("search", "fetch"):
                    stats.elapsed["web"] += duration
                    if stage == "search":
                        stats.search += 1
                        stats.search_ms += round(duration * 1000)
                    else:
                        stats.fetch += 1
                        stats.fetch_ms += round(duration * 1000)
                else:
                    stats.elapsed[stage] += duration
                    if stage == "llm":
                        stats.model += 1
        return timed
    return decorate
