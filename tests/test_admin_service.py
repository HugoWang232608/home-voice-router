"""只在临时目录模拟 launchctl 和 lsof，不访问真实用户任务。"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import plistlib
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import admin_service as service


class AdminServiceTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.plist = home / "LaunchAgents" / "test.plist"
        script = home / "admin.py"
        script.touch()
        python = home / "python"
        python.touch(mode=0o700)
        self.enterContext(patch.multiple(service, HOME=home, PYTHON=python, SCRIPT=script,
                                         PLIST=self.plist, DOMAIN="gui/999", TARGET="gui/999/test"))
        self.enterContext(patch("admin_service.subprocess.run", side_effect=self.run_command))
        self.enterContext(patch("admin_service.time.sleep"))
        self.enterContext(redirect_stdout(StringIO()))
        self.pid = None
        self.port = None
        self.changes = []
        self.failure = None
        self.unknown = False

    def run_command(self, args, **kwargs):
        def result(code=0, output=""):
            return subprocess.CompletedProcess(args, code, output, "")
        if args[0] == "/usr/sbin/lsof":
            self.assertEqual(args[1:], ("-nP", "-iTCP:8771", "-sTCP:LISTEN", "-Fpn"))
            return result(0, self.port) if self.port else result(1)
        self.assertEqual(args[0], "/bin/launchctl")
        action = args[1]
        if action == "print":
            self.assertEqual(args[2], service.TARGET)
            if self.pid is None:
                return result(113)
            argv = service.definition()["ProgramArguments"]
            if self.unknown:
                argv[-1] = "/other/app.py"
            block = "\n".join("\t\t" + arg for arg in argv)
            text = f"\tpath = {self.plist}\n\targuments = {{\n{block}\n\t}}\n"
            return result(0, text + (f"\tpid = {self.pid}\n" if self.pid else ""))
        self.changes.append(action)
        if self.failure == action:
            return result(1)
        if action == "bootout":
            self.assertEqual(args[2:], (service.TARGET,))
            self.pid = self.port = None
        else:
            if action == "bootstrap":
                self.assertEqual(args[2:], (service.DOMAIN, str(self.plist)))
                self.assertTrue(self.plist.exists())
            else:
                self.assertEqual(args[1:], ("kickstart", "-k", service.TARGET))
            self.pid = (self.pid or 100) + 1
            if self.failure != "listen":
                self.port = f"p{self.pid}\nf4\nn127.0.0.1:8771\n"
        return result()

    def test_idempotent_install_restart_status_and_uninstall(self):
        self.assertEqual(service.manage("status"), 1)
        self.assertEqual(service.manage("install"), 0)
        self.assertEqual(service.manage("install"), 0)
        self.assertEqual(self.changes, ["bootstrap"])
        self.assertEqual(self.plist.stat().st_mode & 0o777, 0o600)
        spec = plistlib.loads(self.plist.read_bytes())
        self.assertEqual(spec["Label"], "local.home-voice-router.admin")
        self.assertTrue(spec["KeepAlive"])
        self.assertNotIn("StandardOutPath", spec)
        self.assertNotIn("StandardErrorPath", spec)
        self.assertEqual(spec["ProgramArguments"][1:3], ["-B", "-u"])
        self.assertEqual(service.manage("status"), 0)
        self.assertEqual(service.manage("restart"), 0)
        self.assertEqual(self.pid, 102)
        self.assertEqual(service.manage("uninstall"), 0)
        self.assertEqual(service.manage("uninstall"), 0)
        self.assertFalse(self.plist.exists())
        self.assertEqual(self.changes, ["bootstrap", "kickstart", "bootout"])

    def test_foreign_or_linked_plist_is_not_touched(self):
        self.plist.parent.mkdir()
        self.plist.write_text("unknown")
        for action in ("install", "restart", "uninstall"):
            with self.assertRaises(service.Problem):
                service.manage(action)
        self.assertEqual(self.plist.read_text(), "unknown")
        other = self.plist.rename(self.plist.with_name("other"))
        self.plist.symlink_to(other)
        with self.assertRaises(service.Problem):
            service.manage("install")
        self.assertEqual(self.changes, [])

    def test_preserve_only_supported_env_and_uninstall_from_new_shell(self):
        env = {"HOME_VOICE_ROUTER_LAN_CIDR": "192.168.1.10/24", "HA_CONFIG_PATH": "/example",
               "OTHER_SETTING": "unrelated"}
        with patch.dict(service.os.environ, env, clear=True):
            self.assertEqual(service.manage("install"), 0)
        variables = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(variables["HOME_VOICE_ROUTER_LAN_CIDR"], "192.168.1.10/24")
        self.assertEqual(variables["HA_CONFIG_PATH"], "/example")
        self.assertNotIn("OTHER_SETTING", variables)
        with patch.dict(service.os.environ, {}, clear=True):
            self.assertEqual(service.manage("status"), 0)
            self.assertEqual(service.manage("uninstall"), 0)

    def test_unknown_job_even_with_matching_file(self):
        self.pid = 201
        with self.assertRaises(service.Problem):
            service.manage("install")
        self.plist.parent.mkdir()
        self.plist.write_bytes(plistlib.dumps(service.definition()))
        self.unknown = True
        for action in ("install", "restart", "uninstall"):
            with self.assertRaises(service.Problem):
                service.manage(action)
        self.assertTrue(self.plist.exists())
        self.assertEqual(self.changes, [])

    def test_rejects_conflicts_wrong_pid_and_public_bind(self):
        self.port = "p999\nn127.0.0.1:8771\n"
        with self.assertRaises(service.Problem):
            service.manage("install")
        self.assertFalse(self.plist.exists())
        self.port = None
        service.manage("install")
        for binding in ("p999\nn127.0.0.1:8771\n", "p101\nn*:8771\n",
                        "p101\nn127.0.0.1:8771\nn[::1]:8771\n"):
            self.port = binding
            with self.assertRaises(service.Problem):
                service.manage("restart")
        self.assertEqual(self.changes, ["bootstrap"])

    def test_failed_bootstrap_rolls_back_new_plist_only(self):
        self.failure = "bootstrap"
        with self.assertRaises(service.Problem):
            service.manage("install")
        self.assertFalse(self.plist.exists())
        self.plist.write_bytes(plistlib.dumps(service.definition()))
        with self.assertRaises(service.Problem):
            service.manage("install")
        self.assertTrue(self.plist.exists())

    def test_timeout_after_registration_rolls_back_job_and_file(self):
        self.failure = "listen"
        with patch.object(service.time, "monotonic", side_effect=[0, 26]):
            with self.assertRaises(service.Problem):
                service.manage("install")
        self.assertEqual(self.changes, ["bootstrap", "bootout"])
        self.assertFalse(self.plist.exists())
