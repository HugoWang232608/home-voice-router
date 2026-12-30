"""DeepSeek Search and Fetch APIs used as local function tools."""
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime
import re
import time
import unicodedata
import httpx
from agent import timing
from configuration import ZONE

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
MAX_RESULTS = 5
MAX_FETCH_CHARS = 4000
PREFIX = re.compile(r"^(?:小爱同学,?)?(?:请|麻烦)?(?:帮我|给我)?(?:再|重新|刷新)?(?:联网|上网|网上)?(?:搜索一下|搜索|搜一下|搜搜|查询一下|查一下|查下|查查|看看|查询|播报一下|播报)?")
NEWS = re.compile(r"(?:今天|今日|最新|最近|现在)?(?:的|有啥|有什么|有哪些)?(?:值得关注的|重要的?|最新的?)?"
                  r"(?:科技|国内|国际|全球|热点|体育|财经|娱乐|人工智能|AI)?(?:新闻|资讯|头条|热搜)(?:有哪些|有什么|有什么新消息|说一条|吗|呢)?", re.I)
VERSION = re.compile(r"(?:Python|Home ?Assistant|DeepSeek|iOS|macOS|Android|Chrome|Node\.?js|Ubuntu|Docker|OpenWrt)"
                     r"(?:的)?(?:官网)?(?:的)?(?:当前|目前|现在)?(?:的)?最新(?:稳定|正式|发布)?版(?:本)?(?:的?版本号|号)?(?:是什么|是多少|是哪个|有多新)?", re.I)
REFRESH = re.compile(r"重新|再查|再搜|刷新|实时")
UNCERTAIN = re.compile(r"查不到|没(?:有)?(?:查|搜|找到|获取|拿到)|暂时|抱歉|不能联网|无法|超时|不确定|未能|未找到|未查到|未搜索|请重试")


def public_query(text):
    if len(text) > 100:
        return None
    clean = unicodedata.normalize("NFKC", text).strip(" \t\n。.!！?？")
    clean = PREFIX.sub("", clean).strip()
    query = re.sub(r"[,。]?(?:简短回答|简要回答|只说一条|只要版本号|只说版本号|就说一条)$", "", clean).strip()
    if NEWS.fullmatch(query):
        subject = re.sub(r"^(?:今天|今日|最新|最近|现在)?(?:的|有啥|有什么|有哪些)?(?:值得关注的|重要的?|最新的?)?", "", query)
        subject = re.sub(r"(?:有哪些|有什么|有什么新消息|说一条|吗|呢)$", "", subject)
        return datetime.now(ZONE).strftime("%Y年%m月%d日 ") + subject, clean
    compact = re.sub(r"\s+", "", query)
    if VERSION.fullmatch(compact):
        if compact.lower().startswith("homeassistant"):
            return "Home Assistant 最新正式版补丁版本号 site:github.com/home-assistant/core/releases", clean
        if compact.lower().startswith("python"):
            return "site:python.org/downloads Python latest stable release", clean
        return query + " 官网", clean
    return None


class AnswerCache:
    def __init__(self):
        self.items = OrderedDict()

    def get(self, key, ttl):
        now = time.monotonic()
        while self.items and now - next(iter(self.items.values()))[0] >= ttl:
            self.items.popitem(last=False)
        return self.items[key][1] if key in self.items else None

    def put(self, key, text, stories=()):
        if text and len(text) <= 750 and not UNCERTAIN.search(text):
            self.items.pop(key, None)
            self.items[key] = (time.monotonic(), (text, stories))
            if len(self.items) > 48:
                self.items.popitem(last=False)


@asynccontextmanager
async def connection(transport):
    if isinstance(transport, httpx.AsyncClient):
        yield transport
    else:
        async with httpx.AsyncClient(trust_env=False, transport=transport) as client:
            yield client


def search_tool():
    return {"type": "function", "function": {
        "name": "web_search",
        "description": "联网搜索实时信息。用户询问新闻、最新动态、实时汇率、最新价格、近期事件、你不确定的事实，或明确要求上网搜索时使用。查询或控制家里设备时不要使用。",
        "parameters": {"type": "object", "properties": {
            "query": {"type": "string", "description": "简洁准确的搜索词，可包含时间、地点等限定词"}},
            "required": ["query"], "additionalProperties": False}}}


def fetch_tool():
    return {"type": "function", "function": {
        "name": "web_fetch",
        "description": "抓取指定 HTTP/HTTPS 网页正文。用户给出链接并要求总结、阅读或核对网页内容时使用。",
        "parameters": {"type": "object", "properties": {
            "url": {"type": "string", "description": "完整的 HTTP/HTTPS 链接"}},
            "required": ["url"], "additionalProperties": False}}}


def tools():
    return [search_tool(), fetch_tool()]


def summarize_results(query, results):
    rows = []
    for item in results[:MAX_RESULTS]:
        if not isinstance(item, dict):
            continue
        def field(name, limit):
            value = item.get(name)
            return value.strip()[:limit] if isinstance(value, str) else ""
        title = field("title", 160)
        summary = field("summary", 520) or field("snippet", 520)
        if title or summary:
            rows.append({"title": title, "site": field("site_name", 90), "date": field("date", 40),
                         "url": field("url", 500), "summary": summary})
    return {"query": query, "results": rows}


@timing.measure("search")
async def search(key, transport, query):
    async with connection(transport) as client:
        response = await client.post(SEARCH_URL, headers={"Authorization": "Bearer " + key},
                                     json={"query": query, "count": MAX_RESULTS, "need_content": False}, timeout=6)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("results"), list):
            raise ValueError("Invalid search response")
        return summarize_results(query, data["results"])


@timing.measure("fetch")
async def fetch(key, transport, url):
    async with connection(transport) as client:
        response = await client.post(FETCH_URL, headers={"Authorization": "Bearer " + key},
                                     json={"url": url}, timeout=7)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict) or not isinstance(data.get("content"), str):
            raise ValueError("Invalid fetch response")
        return {"url": url, "title": data.get("title") or "",
                "content": (data.get("content") or "")[:MAX_FETCH_CHARS]}
