"""ASR 管理只使用临时配置、假凭据和模拟的本机服务。"""
import json
import os
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx
import yaml

import admin_asr as asr
from configuration import Invalid


HOST = "192.168.20.30"
ORIGINAL = """asr:
  provider: local    # 主引擎
  fallback: false    # 备用开关
  # fallback_provider: deepseek
  local:
    model: test-model
  cloud:
    workspace_id: private-workspace
    model: test-cloud
""".replace("\n", "\r\n").encode()


class ASRSettings(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "config.yaml"
        self.path.write_bytes(ORIGINAL)
        self.path.chmod(0o640)
        self.backups = root / "backups"
        self.store = root / "settings.json"
        self.store.write_text(json.dumps({"deepseek_key": "fake-private-key"}))
        self.store.chmod(0o600)
        token = root / "asr.token"
        token.write_text("x" * 32)
        token.chmod(0o600)
        self.pid = 100
        self.busy = False
        self.connections = False
        self.old = False
        self.supports_slow = True
        self.crashes = 0
        self.mismatch = False
        self.addr = HOST
        self.restarts = []
        self.enterContext(patch.multiple(asr, FILE=self.path, BACKUPS=self.backups, STORE=self.store,
                                         TOKEN=token, CTL=root / "ctl"))
        self.enterContext(patch.dict(os.environ, DASHSCOPE_API_KEY=""))
        self.enterContext(patch.object(asr.subprocess, "run", side_effect=self.command))
        self.client = self.enterContext(patch.object(asr.httpx, "Client"))
        self.client.return_value.__enter__.return_value.get.side_effect = self.health
        self.rev = asr.snapshot()["revision"]

    def command(self, argv, **kwargs):
        if argv == [str(asr.CTL), "status", "asr"]:
            return SimpleNamespace(returncode=0, stdout=f"asr    {HOST}:8769  已监听，PID {self.pid}\n")
        if argv[0] == asr.LSOF and "-sTCP:LISTEN" in argv:
            self.assertIn(str(self.pid), argv)
            return SimpleNamespace(stdout=f"p{self.pid}\nf5\nn{self.addr}:8769\n")
        if argv[0] == asr.LSOF and "-iTCP:8769" in argv:
            return SimpleNamespace(returncode=0 if self.connections else 1,
                                   stdout="p100" if self.connections else "", stderr="")
        self.assertEqual(argv, [str(asr.CTL), "restart", "asr"])
        self.restarts.append(argv)
        if self.crashes:
            self.crashes -= 1
            raise subprocess.TimeoutExpired("mock", 1)
        self.pid += 1

    def health(self, url, headers):
        self.assertEqual(url, f"http://{HOST}:8769/health")
        self.assertEqual(headers, {"Authorization": "Bearer " + "x" * 32})
        cfg = yaml.safe_load(self.path.read_bytes())["asr"]
        data = asr._mode(cfg)
        if not self.supports_slow or not data["slow_fallback"]:
            del data["slow_fallback"]
        data.update(local_ready="local" in (data["provider"], data["fallback_provider"]), busy=self.busy,
                    unrelated="not-for-browser")
        if self.old:
            del data["busy"], data["fallback_provider"]
        if self.mismatch and len(self.restarts) == 1:
            data["local_ready"] = False
        return httpx.Response(200, request=httpx.Request("GET", url), json=data)

    def apply(self, provider="deepseek", backup="local", consent=True):
        return asr.apply(provider, backup is not None, backup, self.rev, consent)

    def test_unconfigured_optional_asr(self):
        self.client.reset_mock()
        self.path.unlink()
        self.assertEqual(asr.snapshot(), {"configured": False})
        self.client.assert_not_called()

    def test_manual_restart_without_control_script(self):
        with patch.object(asr, "CTL", None):
            self.client.reset_mock()
            self.assertFalse(asr.snapshot()["can_restart"])
            with self.assertRaises(Invalid):
                self.apply(consent=False)
            self.assertEqual(self.path.read_bytes(), ORIGINAL)
            saved = self.apply()
            self.assertEqual(saved, asr.snapshot())
            self.assertIsNone(saved["running"])
            self.assertEqual(saved["provider"], "deepseek")
            self.assertEqual(next(self.backups.iterdir()).read_bytes(), ORIGINAL)
            self.assertFalse(self.restarts)
            self.client.assert_not_called()

    def test_snapshot_private_health_and_credentials(self):
        result = asr.snapshot()
        self.assertTrue(result["deepseek_ready"])
        self.assertFalse(result["cloud_ready"])
        self.assertTrue(result["online"])
        self.assertTrue(result["running"]["local_ready"])
        self.assertIsNone(result["fallback_provider"])
        for hidden in (HOST, "fake-private-key", "private-workspace", "not-for-browser", "x" * 32):
            self.assertNotIn(hidden, str(result))
        self.assertFalse(self.client.call_args.kwargs["follow_redirects"])
        self.assertFalse(self.client.call_args.kwargs["trust_env"])
        self.old = True
        self.assertEqual(asr.snapshot()["running"], result["running"])

    def test_external_address_never_receives_health_credentials(self):
        self.client.reset_mock()
        self.addr = "192.168.20.99"
        self.assertIsNone(asr.snapshot()["running"])
        with self.assertRaises(Invalid):
            self.apply()
        self.client.assert_not_called()
        self.assertFalse(self.restarts)

    def test_unknown_legacy_backup_not_guessed(self):
        self.old = True
        self.path.write_bytes(ORIGINAL.replace(b"fallback: false", b"fallback: true"))
        data = asr.snapshot()
        self.assertEqual(data["fallback_provider"], "cloud")
        self.assertIsNone(data["running"]["fallback_provider"])

    def test_all_modes_round_trip_preserve_comments_and_private_backup(self):
        with patch.dict(os.environ, DASHSCOPE_API_KEY="mock"):
            for primary, backup in [("local", "deepseek"), ("local", "cloud"), ("deepseek", "local"),
                                    ("deepseek", None), ("cloud", None), ("local", None)]:
                previous = self.path.read_bytes()
                saved = self.apply(primary, backup, consent=primary != "local" or bool(backup))
                self.assertEqual(saved, asr.snapshot())
                self.assertEqual(saved["provider"], primary)
                self.assertEqual(saved["running"]["fallback_provider"], backup)
                self.assertNotEqual(saved["revision"], self.rev)
                self.rev = saved["revision"]
                self.assertIn(previous, [f.read_bytes() for f in self.backups.iterdir()])
        self.assertEqual(len(self.restarts), 6)
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o640)
        self.assertEqual(self.backups.stat().st_mode & 0o777, 0o700)
        self.assertTrue(all(f.stat().st_mode & 0o777 == 0o600 for f in self.backups.iterdir()))

    def test_no_op_and_invalid_submissions_never_change_settings(self):
        self.assertEqual(self.apply("local", None, False), asr.snapshot())
        for primary, enabled, backup, consent in [
                ("local", False, "deepseek", True), ("deepseek", False, "local", True),
                ("cloud", True, "local", True), ("local", True, None, True), ("local", True, "local", True),
                ("local", True, "deepseek", False), ("deepseek", False, None, 1),
                ("deepseek", 1, "local", True), ("deepseek", False, None, False),
                ("cloud", False, None, True), ("local", True, "cloud", True),
                (["local"], False, None, False), ("local", "false", None, False)]:
            with self.subTest(primary=primary, backup=backup), self.assertRaises(Invalid):
                asr.apply(primary, enabled, backup, self.rev, consent)
        self.assertFalse(self.restarts)
        self.assertFalse(self.backups.exists())
        self.assertEqual(self.path.read_bytes(), ORIGINAL)

    def test_slow_fallback_requires_explicit_opt_in_and_clears_on_mode_change(self):
        def check(saved, enabled):
            self.assertEqual(saved, asr.snapshot())
            self.assertIs(saved["slow_fallback"], enabled)
            self.assertIs(saved["running"]["slow_fallback"], enabled)
            self.assertIs(yaml.safe_load(self.path.read_bytes())["asr"].get("slow_fallback", False), enabled)
            self.rev = saved["revision"]

        check(asr.snapshot(), False)
        check(self.apply("local", "deepseek"), False)
        with patch.dict(os.environ, DASHSCOPE_API_KEY="mock"):
            for primary, backup in [("local", "deepseek"), ("local", None), ("local", "cloud"), ("deepseek", "local")]:
                check(asr.apply("local", True, "deepseek", self.rev, True, slow_fallback=True), True)
                before = len(self.restarts)
                check(asr.apply("local", True, "deepseek", self.rev, True, slow_fallback=True), True)
                self.assertEqual(len(self.restarts), before)
                check(self.apply(primary, backup, consent=bool(backup)), False)
        self.assertIn(b"  slow_fallback: false\r\n", self.path.read_bytes())

    def test_slow_fallback_rejects_invalid_modes_types_and_missing_consent(self):
        with patch.dict(os.environ, DASHSCOPE_API_KEY="mock"):
            for primary, backup, consent, slow in [
                    ("local", None, True, True), ("local", "cloud", True, True),
                    ("deepseek", "local", True, True), ("cloud", None, True, True),
                    ("local", "deepseek", False, True), ("local", "deepseek", True, "true"),
                    ("local", "deepseek", True, 1), ("local", "deepseek", True, None)]:
                with self.subTest(primary=primary, backup=backup, slow=slow), self.assertRaises(Invalid):
                    asr.apply(primary, backup is not None, backup, self.rev, consent, slow_fallback=slow)
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertFalse(self.restarts)

    def test_slow_fallback_unsupported_worker_triggers_rollback(self):
        self.supports_slow = False
        with self.assertRaisesRegex(Invalid, "已恢复"):
            asr.apply("local", True, "deepseek", self.rev, True, slow_fallback=True)
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertEqual(len(self.restarts), 2)

    def test_unavailable_key_blocks_online_and_fallback(self):
        self.store.chmod(0o644)
        self.assertFalse(asr.snapshot()["deepseek_ready"])
        with self.assertRaises(Invalid):
            self.apply()
        self.store.chmod(0o600)
        for invalid in ("invalid", '{"deepseek_key": " "}', '{"deepseek_key": "bad\\nkey"}'):
            self.store.write_text(invalid)
            with self.assertRaises(Invalid):
                self.apply("local", "deepseek")
        self.store.unlink()
        with self.assertRaises(Invalid):
            self.apply("deepseek", None)
        self.assertFalse(self.restarts)

    def test_invalid_yaml_and_links_rejected(self):
        self.path.write_bytes(ORIGINAL.replace(b"  local:", b"  provider: local\n  local:"))
        with self.assertRaises(Invalid):
            asr.snapshot()
        actual = self.path.with_suffix(".orig")
        self.path.rename(actual)
        actual.write_bytes(ORIGINAL)
        self.path.symlink_to(actual)
        with self.assertRaises(Invalid):
            self.apply()
        self.path.unlink()
        self.path.hardlink_to(actual)
        with self.assertRaises(Invalid):
            self.apply()
        self.assertFalse(self.restarts)

    def test_busy_worker_and_active_request_block_restart(self):
        for self.busy, self.connections in ((True, False), (False, True)):
            with self.assertRaisesRegex(Invalid, "正在使用"):
                self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
        self.assertFalse(self.restarts)

    def test_stale_edit_and_concurrent_write(self):
        edited = ORIGINAL + b"# external\n"
        self.path.write_bytes(edited)
        with self.assertRaisesRegex(Invalid, "刷新"):
            self.apply()
        self.path.write_bytes(ORIGINAL)
        with patch.object(asr, "_backup", side_effect=lambda _: self.path.write_bytes(edited)):
            with self.assertRaisesRegex(Invalid, "刷新"):
                self.apply()
        self.assertEqual(self.path.read_bytes(), edited)
        self.assertFalse(self.restarts)

    def test_health_mismatch_and_restart_error_restore_previous_config(self):
        for self.mismatch, self.crashes in ((True, 0), (False, 1)):
            self.restarts.clear()
            with self.assertRaisesRegex(Invalid, "已恢复"):
                self.apply()
            self.assertEqual(len(self.restarts), 2)
            self.assertEqual(self.path.read_bytes(), ORIGINAL)

    def test_rollback_never_overwrites_manual_changes(self):
        edited = ORIGINAL + b"# external\n"
        def failed(*args):
            self.path.write_bytes(edited)
            raise Invalid("error")
        with patch.object(asr, "_restart", side_effect=failed):
            with self.assertRaisesRegex(Invalid, "无法回滚"):
                self.apply()
        self.assertEqual(self.path.read_bytes(), edited)

    def test_failed_recovery_reported(self):
        self.crashes = 2
        with self.assertRaisesRegex(Invalid, "恢复未确认"):
            self.apply()
        self.assertEqual(self.path.read_bytes(), ORIGINAL)
