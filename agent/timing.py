"""每个 HTTP 请求独立计时，只记录固定标签、计数和耗时。"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
import time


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


active = ContextVar("request_timing", default=None)


@contextmanager
def trace():
    stats = Timing()
    token = active.set(stats)
    start = time.perf_counter()
    status = "ok"
    try:
        yield
    except Exception as exc:
        status = type(exc).__name__
        raise
    finally:
        active.reset(token)
        total = round((time.perf_counter() - start) * 1000)
        stages = " ".join(f"{name}_ms={round(value * 1000)}" for name, value in stats.elapsed.items())
        if stats.route == "web":
            stages = (f"path={stats.web_path} model_calls={stats.model} search_calls={stats.search} "
                      f"fetch_calls={stats.fetch} search_ms={stats.search_ms} fetch_ms={stats.fetch_ms} " + stages)
        print(time.strftime("%F %T"), "ROUTER_TIMING", f"route={stats.route} tools={stats.tools}",
              f"entities={stats.entities}", stages, f"total_ms={total} status={status}", flush=True)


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
            finally:
                duration = time.perf_counter() - start
                stats.elapsed[stage] += duration
                if stage == "llm":
                    stats.model += 1
                if stage == "web":
                    name = args[1].get("function", {}).get("name")
                    if name == "web_search":
                        stats.search += 1
                        stats.search_ms += round(duration * 1000)
                    elif name == "web_fetch":
                        stats.fetch += 1
                        stats.fetch_ms += round(duration * 1000)
        return timed
    return decorate
