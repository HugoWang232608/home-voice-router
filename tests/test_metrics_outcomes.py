"""使用合成日志核对请求结果，未识别的标签不会传到控制台。"""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import time
import unittest

import admin_metrics
from agent import timing


LOCAL = ("ROUTER_TIMING route=local tools=0 entities=1 model_calls=0 "
         "llm_ms=0 ha_ms=92 web_ms=0 total_ms=100 status=ok")
WEB = ("ROUTER_TIMING route=web tools=2 entities=0 path=direct model_calls=0 search_calls=1 "
       "fetch_calls=0 search_ms=823 fetch_ms=0 llm_ms=0 ha_ms=0 web_ms=823 total_ms=828 status=ok")


class OutcomeTests(unittest.TestCase):
    def read(self, *lines):
        stamp = time.strftime("%F %T")
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "router.log").write_text("".join(f"{stamp} {s}\n" for s in lines))
            return admin_metrics.metrics(folder)["router"]

    def test_http_success_is_distinct_from_outcome(self):
        for outcome in ("ok", "verified", "sent", "unconfirmed", "failed", "partial", "unavailable",
                        "empty", "blocked", "pending", "queued", "cancelled", "disabled"):
            with self.subTest(outcome=outcome):
                row, = self.read(LOCAL + " outcome=" + outcome)
                self.assertEqual((row["status"], row["outcome"]), ("ok", outcome))
                self.assertEqual((row["tools"], row["entities"], row["model_calls"]), (0, 1, 0))
                self.assertNotIn("search_calls", row)

    def test_search_timeout_retains_counts(self):
        row, = self.read(WEB + " outcome=timeout stage=search")
        self.assertEqual(row["outcome"], "timeout")
        self.assertEqual(row["stage"], "search")
        self.assertEqual(row["path"], "direct")
        self.assertEqual((row["model_calls"], row["search_calls"], row["fetch_calls"]), (0, 1, 0))
        self.assertEqual((row["search_ms"], row["fetch_ms"]), (823, 0))

    def test_router_trace_round_trip(self):
        output = StringIO()
        with redirect_stdout(output):
            with timing.trace():
                timing.select("web", tools=2)
                timing.web_path("cache")
            with timing.trace():
                timing.select("local", entities=1)
                timing.mark("unconfirmed", "readback")
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "router.log").write_text(output.getvalue())
            local, web = admin_metrics.metrics(folder)["router"]
        self.assertEqual((local["status"], local["outcome"], local["stage"]),
                         ("ok", "unconfirmed", "readback"))
        self.assertEqual((web["path"], web["model_calls"], web["search_calls"]), ("cache", 0, 0))

    def test_router_busy_and_errors_preserve_both_labels(self):
        row, = self.read(LOCAL.replace("route=local", "route=busy") + " outcome=busy")
        self.assertEqual((row["route"], row["outcome"]), ("busy", "busy"))
        row, = self.read(LOCAL.replace("status=ok", "status=ReadTimeout") + " outcome=timeout")
        self.assertEqual((row["status"], row["outcome"]), ("ReadTimeout", "timeout"))

    def test_missing_fields_not_invented_for_legacy_records(self):
        row, = self.read(LOCAL.replace(" model_calls=0", ""))
        self.assertNotIn("outcome", row)
        self.assertNotIn("model_calls", row)
        row, = self.read(WEB)
        self.assertNotIn("outcome", row)
        self.assertEqual(row["search_calls"], 1)

    def test_untrusted_fields_do_not_escape(self):
        row, = self.read(LOCAL + " outcome=private_note stage=private", LOCAL + " outcome=ok query=private",
                         WEB.replace("fetch_calls=0", "fetch_calls=-1"), WEB + " outcome=<private>",
                         WEB.replace("search_ms=823", "search_ms=" + "7" * 12))
        self.assertEqual(row["outcome"], "unknown")
        self.assertNotIn("stage", row)
        self.assertNotIn("private", str(row))
