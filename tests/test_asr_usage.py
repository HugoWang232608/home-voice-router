"""Only fixed, measured ASR usage data reaches the admin page."""
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import admin_metrics
from tests.test_admin_metrics import ASR, NOW, line


class Usage(unittest.TestCase):
    def setUp(self):
        self.logs = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(admin_metrics.time, "time", return_value=NOW))

    def test_existing_and_current_formats_can_coexist(self):
        (self.logs / "asr.log.1").write_text(line(ASR, 3) + line(ASR + " provider=local", 2))
        (self.logs / "asr.log").write_text(
            line(ASR + " provider=deepseek audio_ms=1001 fallback=1", 1) +
            line(ASR + " provider=cloud audio_ms=25000 fallback=0"))
        self.assertEqual(admin_metrics.metrics(self.logs)["asr"], [
            dict(ts=NOW, ms=185, status="200", provider="cloud", audio_ms=25000, fallback=False),
            dict(ts=NOW-1, ms=185, status="200", provider="deepseek", audio_ms=1001, fallback=True),
            dict(ts=NOW-2, ms=185, status="200", provider="local"),
            dict(ts=NOW-3, ms=185, status="200")])

    def test_failure_and_invalid_durations_do_not_create_usage(self):
        (self.logs / "asr.log").write_text(
            line(ASR.replace("200", "503") + " provider=deepseek audio_ms=1000 fallback=1") +
            line(ASR.replace("200", "429") + " provider=none", 1) +
            line(ASR + " provider=deepseek audio_ms=25001 fallback=0", 2))
        rows = admin_metrics.metrics(self.logs)["asr"]
        self.assertEqual([r["status"] for r in rows], ["503", "429", "200"])
        for row in rows:
            self.assertNotIn("audio_ms", row)
            self.assertNotIn("fallback", row)
        self.assertNotIn("provider", rows[0])
        self.assertNotIn("provider", rows[1])

    def test_slow_attempt_is_separate_from_which_engine_won(self):
        local = ASR + " provider=local audio_ms=1234 fallback=0 slow="
        (self.logs / "asr.log").write_text(
            line(local + "1") + line(local + "failed", 1) +
            line(ASR + " provider=deepseek audio_ms=1234 fallback=1 slow=1", 2) +
            line(local + "other", 3) + line(local + "1 secret=secret", 4))
        rows = admin_metrics.metrics(self.logs)["asr"]
        self.assertEqual([(r["provider"], r["fallback"], r["slow"]) for r in rows],
                         [("local", False, "1"), ("local", False, "failed"), ("deepseek", True, "1")])

    def test_no_extra_data_and_no_arbitrary_provider(self):
        (self.logs / "asr.log").write_text("".join(line(ASR + suffix) for suffix in (
            " provider=secret", " provider=local audio_ms=1 fallback=2",
            " provider=deepseek audio_ms=123 fallback=1 secret=secret", " audio_ms=123 fallback=0",
            " provider=deepseek audio_ms=123", " provider=deepseek audio_ms=0 fallback=1",
            " provider=local audio_ms=-1 fallback=0", " provider=cloud audio_ms=999999 fallback=1")))
        self.assertEqual(admin_metrics.metrics(self.logs)["asr"], [])
