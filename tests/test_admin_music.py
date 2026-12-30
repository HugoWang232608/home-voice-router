"""验证管理端到 Router 的请求和显示字段。所有 HTTP 调用均在内存中模拟。"""
import json
import unittest
from unittest.mock import patch

import httpx

import admin_music as proxy
from configuration import Invalid


class MusicProxyTests(unittest.TestCase):
    def setUp(self):
        self.calls = []
        self.token = "t" * 40
        self.settings = self.enterContext(patch.object(proxy.settings, "load_settings",
                                                      return_value={"token": self.token}))
        self.transport = self.enterContext(patch.object(
            httpx, "HTTPTransport", side_effect=lambda **kwargs: httpx.MockTransport(self.handle)))

    def handle(self, request):
        self.calls.append(request)
        self.assertEqual(request.url.host, proxy.HOST)
        self.assertEqual(request.url.port, 8770)
        self.assertEqual(request.headers["Authorization"], "Bearer " + self.token)
        self.assertFalse(request.url.query)
        return self.reply

    def test_invalid_bind_fails_before_loading_any_credentials(self):
        for host in ("0.0.0.0", "203.0.113.1", "example.invalid", "127.0.0.1:80"):
            with patch.object(proxy, "HOST", host):
                self.assertFalse(proxy.status()["available"])
        self.settings.assert_not_called()
        self.transport.assert_not_called()

    def test_status_only_passes_display_fields(self):
        self.reply = httpx.Response(200, json={
            "available": True, "state": "playing", "position": 2, "duration": 95,
            "mode": "singlePlay", "volume": -1, "playlist": "Music", "reason": "private",
            "song": {"title": "春风", "artist": "甲", "id": "private", "cover": "http://private"},
            "playlists": [{"name": "Music", "count": 6, "error": "private"}, {"name": "private"}],
            "token": self.token, "account_id": "private", "device_id": "private"})
        result = proxy.status()
        self.transport.assert_called_once_with(local_address=proxy.HOST, trust_env=False)
        request, = self.calls
        self.assertEqual((request.method, request.url.path, request.content), ("GET", "/v1/music/status", b""))
        self.assertNotIn("content-length", request.headers)
        self.assertNotRegex(str(result), "private|token|account_id|device_id|http:")
        self.assertEqual((result["state"], result["mode"], result["volume"]), ("playing", "singlePlay", None))
        self.assertEqual(result["song"], {"title": "春风", "artist": "甲"})

    def test_search_sends_only_valid_parameters(self):
        self.reply = httpx.Response(200, json={"name": "收藏", "total": 21, "page": 2,
            "items": [{"title": "春风", "artist": "歌手", "url": "private", "id": 1}]})
        result = proxy.search("收藏", "春", 2)
        self.assertEqual(result["items"], [{"title": "春风", "artist": "歌手"}])
        with self.assertRaises(Invalid):
            proxy.search("其他", "")
        request, = self.calls
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/music/library"))
        self.assertEqual(json.loads(request.content), {"playlist": "收藏", "query": "春", "page": 2})

    def test_errors_do_not_forward_internal_details_or_redirect(self):
        for reply in (httpx.Response(401, text="private"), httpx.Response(302, headers={"Location": "/private"}),
                      httpx.Response(200, text="private"), httpx.Response(200, json={"reason": "private"}),
                      httpx.Response(200, content=b"x" * (proxy.MAX_RESPONSE + 1))):
            self.reply = reply
            self.calls.clear()
            result = proxy.status()
            self.assertFalse(result["available"])
            self.assertNotIn("private", str(result))
            self.assertEqual(len(self.calls), 1)
        self.settings.side_effect = SystemExit("private")
        self.assertNotIn("private", str(proxy.status()))
        self.assertEqual(len(self.calls), 1)

    def test_unavailable_player_keeps_counts(self):
        self.reply = httpx.Response(200, json={"available": False, "reason": "binding",
            "playlists": [{"name": "收藏", "count": 0}, {"name": "Music", "count": 30}]})
        result = proxy.status()
        self.assertIn("绑定", result["reason"])
        self.assertEqual([p["count"] for p in result["playlists"]], [30, 0])

    def test_action_is_one_shot_even_if_acknowledgement_is_lost(self):
        command = {"action": "previous", "revision": "2" * 32}
        self.reply = httpx.Response(200, json={"outcome": "sent", "token": "private", "body": "private"})
        self.assertEqual(proxy.action(command), {"outcome": "sent"})
        request, = self.calls
        self.assertEqual((request.method, request.url.path), ("POST", "/v1/music/action"))
        self.assertEqual(json.loads(request.content), command)
        self.calls.clear()
        self.reply = httpx.Response(302, headers={"Location": "http://private"})
        self.assertEqual(proxy.action(command), {"outcome": "unconfirmed"})
        self.assertEqual(len(self.calls), 1)
        self.transport.side_effect = httpx.ReadTimeout("private")
        self.assertEqual(proxy.action(command), {"outcome": "unconfirmed"})
        self.assertEqual(self.transport.call_count, 3)

    def test_control_metadata_is_allowlisted(self):
        self.reply = httpx.Response(200, json={"available": True, "state": "playing",
            "revision": "a" * 32, "actions": ["next", "pause", "toggle", "change-device"]})
        status = proxy.status()
        self.assertEqual(set(status["actions"]), {"next", "pause"})
        self.assertEqual(status["revision"], "a" * 32)
        self.reply = httpx.Response(200, json={"name": "Music", "total": 1, "page": 1,
             "items": [{"title": "春风", "selection": "a" * 64, "device_id": "private"}]})
        item, = proxy.search("Music", "")["items"]
        self.assertEqual(item, {"title": "春风", "artist": "", "selection": "a" * 64})
