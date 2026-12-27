"""管理设置的离线写入、重启保护和恢复测试，数据只落在临时目录。"""
from datetime import timedelta
from pathlib import Path
import subprocess
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import yaml

import admin_settings as settings
from configuration import Invalid


class SettingsTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.file = root / "dialogue.yaml"
        self.backups = root / "archives"
        self.enterContext(patch.multiple(settings, FILE=self.file, BACKUPS=self.backups, CTL=root / "mock-ctl"))
        self.enterContext(patch.dict(settings.DIALOGUE, web_search=True, max_tokens=450))
        self.tasks = self.enterContext(patch.object(settings.scheduler, "read_tasks", return_value=[]))
        self.run = self.enterContext(patch.object(settings.subprocess, "run"))
        text = yaml.safe_dump(settings.DIALOGUE, allow_unicode=True, sort_keys=False)
        self.before = text.replace("max_tokens: 450", "max_tokens:   450  # 保留注释").replace("\n", "\r\n").encode()
        self.file.write_bytes(self.before)
        self.file.chmod(0o640)
        self.view = settings.snapshot()
        self.values = dict(self.view["values"], web_search=False, max_tokens=512)
        self.revision = self.view["revision"]

    def test_apply_preserves_other_settings_and_private_backup(self):
        self.assertEqual(set(self.view), {"model", "revision", "values", "can_restart"})
        self.assertTrue(self.view["can_restart"])
        self.assertEqual(set(self.view["values"]), set(settings.KEYS))
        result = settings.apply(self.values, self.revision)
        self.assertEqual(result, settings.snapshot())
        self.assertNotEqual(result["revision"], self.revision)
        self.assertEqual(result["values"], self.values)
        self.assertEqual(self.file.read_bytes(), self.before.replace(b"web_search: true", b"web_search: false")
                         .replace(b"max_tokens:   450", b"max_tokens:   512"))
        self.assertEqual(self.file.stat().st_mode & 0o777, 0o640)
        backup, = self.backups.iterdir()
        self.assertEqual(backup.read_bytes(), self.before)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.backups.stat().st_mode & 0o777, 0o700)
        self.assertEqual(settings.DIALOGUE["max_tokens"], 512)
        self.assertEqual(self.run.call_args.args[0], [str(settings.CTL), "restart", "router"])
        self.run.assert_called_once()

    def test_noop_and_invalid_requests_never_restart(self):
        self.assertEqual(settings.apply(self.view["values"], self.revision), self.view)
        for update in ({"max_tokens": 0}, {"max_tokens": True}, {"max_tokens": 4097}, {"history_chars": 12001},
                       {"web_cache_seconds": -1}, {"web_timeout_seconds": 21}, {"web_search": 1},
                       {"local_memory": "false"}, {"web_fast": None}, {"model": "bad"}, {"confirm": "改动"},
                       {"confirm_writes": False}):
            with self.subTest(update=update), self.assertRaises(Invalid):
                settings.apply({**self.values, **update}, self.revision)
        with self.assertRaises(Invalid):
            settings.apply({}, self.revision)
        self.assertFalse(self.backups.exists())
        self.assertEqual(self.before, self.file.read_bytes())
        self.run.assert_not_called()

    @patch.object(settings, "CTL", None)
    def test_no_control_script_saves_without_running_any_process(self):
        self.assertFalse(settings.snapshot()["can_restart"])
        result = settings.apply(self.values, self.revision)
        self.assertEqual(result["values"], self.values)
        self.assertFalse(result["can_restart"])
        with self.assertRaisesRegex(Invalid, "手动重启"):
            settings.restart()
        self.run.assert_not_called()

    def test_legacy_yaml_only_appends_the_edited_new_field(self):
        old = {key: value for key, value in settings.DIALOGUE.items()
               if key not in settings.DIALOGUE_DEFAULTS}
        text = yaml.safe_dump(old, allow_unicode=True).replace("\n", "\r\n").rstrip().encode()
        self.file.write_bytes(text)
        state = settings.snapshot()
        self.assertEqual(state["values"]["web_fast"], settings.DIALOGUE_DEFAULTS["web_fast"])
        toggled = not state["values"]["web_fast"]
        results = settings.apply({**state["values"], "web_fast": toggled}, state["revision"])
        self.assertEqual(self.file.read_bytes(),
                         text + f"\r\nweb_fast: {str(toggled).lower()}\r\n".encode())
        self.assertEqual(results["values"]["web_fast"], toggled)
        self.run.assert_called_once()

    def test_stale_editor_and_change_while_saving(self):
        edited = self.before + b"# editor\n"
        self.file.write_bytes(edited)
        with self.assertRaisesRegex(Invalid, "刷新"):
            settings.apply(self.values, self.revision)
        self.file.write_bytes(self.before)
        with patch.object(settings, "_backup", side_effect=lambda _: self.file.write_bytes(edited)):
            with self.assertRaisesRegex(Invalid, "刷新"):
                settings.apply(self.values, self.revision)
        self.assertEqual(self.file.read_bytes(), edited)
        self.run.assert_not_called()

    def test_symlink_and_invalid_yaml(self):
        self.file.write_bytes(self.before + b"max_tokens: 800\n")
        with self.assertRaises(Invalid):
            settings.snapshot()
        target = self.file.with_suffix(".target")
        self.file.rename(target)
        self.file.symlink_to(target)
        with self.assertRaises(Invalid):
            settings.apply(self.values, self.revision)
        self.assertTrue(self.file.is_symlink())
        self.run.assert_not_called()

    def test_schedule_protects_manual_restart_and_apply(self):
        now = settings.scheduler.local_now()
        self.tasks.return_value = [SimpleNamespace(when=SimpleNamespace(at=now + timedelta(seconds=60)))]
        with self.assertRaisesRegex(Invalid, "60 秒"):
            settings.apply(self.values, self.revision)
        with self.assertRaisesRegex(Invalid, "60 秒"):
            settings.restart()
        self.assertEqual(self.file.read_bytes(), self.before)
        self.run.assert_not_called()
        self.tasks.return_value = []
        self.assertEqual(settings.restart(), self.view)
        self.run.assert_called_once()

    def test_failed_restart_restores_original_config(self):
        self.run.side_effect = [subprocess.TimeoutExpired("mock", 1), None]
        with self.assertRaisesRegex(Invalid, "已恢复"):
            settings.apply(self.values, self.revision)
        self.assertEqual(self.file.read_bytes(), self.before)
        self.assertEqual(self.run.call_count, 2)
        self.assertEqual(settings.DIALOGUE["max_tokens"], 450)

    def test_failure_cannot_overwrite_external_edits(self):
        def failed(*args, **kwargs):
            self.file.write_bytes(self.before + b"# external\n")
            raise subprocess.CalledProcessError(1, "mock")

        self.run.side_effect = failed
        with self.assertRaisesRegex(Invalid, "无法回滚"):
            settings.apply(self.values, self.revision)
        self.assertEqual(self.file.read_bytes(), self.before + b"# external\n")
        self.run.assert_called_once()

    def test_failed_recovery_is_reported(self):
        self.run.side_effect = OSError("private details")
        with self.assertRaisesRegex(Invalid, "服务恢复未确认"):
            settings.apply(self.values, self.revision)
        self.assertEqual(self.file.read_bytes(), self.before)
        self.assertEqual(self.run.call_count, 2)
