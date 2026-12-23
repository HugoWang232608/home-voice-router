"""HA-MCP 的 HTTP 传输及协议解析。"""
import json
import uuid


class Failure(Exception):
    pass


class MCP:

    def __init__(self, url, client):
        self.url = url
        self.client = client
        self.version = None
        self.headers = {"Accept": "application/json, text/event-stream"}

    async def rpc(self, method, params, notify=False):
        message = {"jsonrpc": "2.0", "method": method, "params": params}
        if not notify:
            message["id"] = uuid.uuid4().hex
        async with self.client.stream("POST", self.url, headers=self.headers,
                                      json=message, timeout=5) as response:
            response.raise_for_status()
            if notify:
                return
            if method == "initialize" and "mcp-session-id" in response.headers:
                self.headers["MCP-Session-Id"] = response.headers["mcp-session-id"]
            if "text/event-stream" in response.headers.get("content-type", ""):
                data = []
                packet = {}
                async for line in response.aiter_lines():
                    if line.startswith("data:"):
                        data.append(line[5:].strip())
                    elif line == "" and data:
                        packet = json.loads("\n".join(data))
                        data = []
                        if packet.get("id") == message["id"]:
                            break
            else:
                packet = json.loads(await response.aread())
        if packet.get("id") != message["id"] or packet.get("error") or not isinstance(packet.get("result"), dict):
            raise Failure
        return packet["result"]

    async def call(self, name, args):
        if not self.version:
            info = await self.rpc("initialize", {"protocolVersion": "2025-06-18",
                "capabilities": {}, "clientInfo": {"name": "home-voice-router", "version": "1.0"}})
            self.headers["MCP-Protocol-Version"] = info["protocolVersion"]
            await self.rpc("notifications/initialized", {}, notify=True)
            self.version = info["protocolVersion"]
        result = await self.rpc("tools/call", {"name": name, "arguments": args})
        if result.get("isError"):
            raise Failure
        payload = result.get("structuredContent")
        if not isinstance(payload, dict) or not payload:
            payload = json.loads(result["content"][0]["text"])
        if set(payload) == {"result"} and isinstance(payload["result"], dict):
            payload = payload["result"]
        if payload.get("success") is False or payload.get("error"):
            raise Failure
        return payload

    async def write(self, action):
        result = await self.call("ha_call_service", action.service())
        if "success" not in result:
            result = result.get("data", {})
        if result.get("success") is not True or result.get("partial"):
            raise Failure
