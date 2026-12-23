"""DeepSeek Search and Fetch APIs used as local function tools."""
import httpx

SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
FETCH_URL = "https://api.deepseek.com/v1/tools/fetch"
MAX_RESULTS = 5
MAX_FETCH_CHARS = 4000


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
        rows.append({
            "title": item.get("title") or "",
            "site": item.get("site_name") or "",
            "date": item.get("date") or "",
            "url": item.get("url") or "",
            "summary": item.get("summary") or item.get("snippet") or "",
        })
    return {"query": query, "results": rows}


async def search(key, transport, query):
    async with httpx.AsyncClient(trust_env=False, transport=transport, timeout=10) as client:
        response = await client.post(SEARCH_URL, headers={"Authorization": "Bearer " + key},
                                     json={"query": query, "count": MAX_RESULTS, "need_content": False})
        response.raise_for_status()
        return summarize_results(query, response.json().get("results") or [])


async def fetch(key, transport, url):
    async with httpx.AsyncClient(trust_env=False, transport=transport, timeout=12) as client:
        response = await client.post(FETCH_URL, headers={"Authorization": "Bearer " + key},
                                     json={"url": url})
        response.raise_for_status()
        data = response.json()
        return {"url": url, "title": data.get("title") or "",
                "content": (data.get("content") or "")[:MAX_FETCH_CHARS]}
