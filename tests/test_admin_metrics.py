"""后台指标只消费合成日志和模拟的 home-voice-router-ctl 输出。"""
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import admin_metrics as metrics


NOW = 1_800_000_000


def line(record, age=0):
    return time.strftime("%F %T", time.localtime(NOW - age)) + " " + record + "\n"


ROUTER = ("ROUTER_TIMING route=local tools=0 entities=0 llm_ms=0 ha_ms=19 web_ms=0 "
          "total_ms=22 status=ok")
WEB = ("ROUTER_TIMING route=web tools=2 entities=0 path=direct model_calls=1 search_calls=1 "
       "fetch_calls=0 search_ms=240 fetch_ms=0 llm_ms=460 ha_ms=0 web_ms=240 total_ms=705 status=ok")
ASR = "ASR_TIMING status=200 total_ms=185"
JOB = "SCHEDULE_RUN id=12 status=verified"


class MetricsTests(unittest.TestCase):
    def setUp(self):
        self.logs = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(metrics.time, "time", return_value=NOW))

    def test_reads_rotated_and_current_samples(self):
        (self.logs / "router.log.1").write_text(line(ROUTER, 86400) + line(JOB, 30))
        (self.logs / "router.log").write_text(
            line(WEB, 10) + line(ROUTER.replace("status=ok", "status=Invalid"), 20)
            + line("SCHEDULE_RUN id=15 status=missed"))
        (self.logs / "asr.log").write_text(line(ASR, 3))
        result = metrics.metrics(self.logs)
        self.assertEqual(result["router"][0], dict(ts=NOW - 10, ms=705, route="web", path="direct",
                                                 llm=460, web=240, ha=0, status="ok", tools=2,
                                                 entities=0, model_calls=1, search_calls=1,
                                                 fetch_calls=0, search_ms=240, fetch_ms=0))
        self.assertEqual([r["ts"] for r in result["router"]], [NOW-10, NOW-20, NOW-86400])
        self.assertEqual(result["router"][1]["status"], "Invalid")
        self.assertEqual(result["router"][2]["path"], "")
        self.assertEqual(result["asr"], [dict(ts=NOW-3, ms=185, status="200")])
        self.assertEqual(result["jobs"], [dict(ts=NOW, id=15, status="missed"),
                                          dict(ts=NOW-30, id=12, status="verified")])

    def test_clock_is_local_and_engine_events_do_not_inflate_usage(self):
        (self.logs / "router.log").write_text(line(
            "ROUTER_TIMING route=local_time tools=0 entities=0 model_calls=0 llm_ms=0 "
            "ha_ms=0 web_ms=0 total_ms=0 status=ok outcome=ok"))
        (self.logs / "asr.log").write_text(
            line("ASR_DETAIL idle_s=10 receive_ms=2 recognize_ms=1600 trigger=slow result=local "
                 "req=1234 audio_ms=1200 first=0 warm_age_s=15 warming=0")
            + line("ASR_TIMING status=200 total_ms=1603 provider=local audio_ms=1200 fallback=0 slow=1")
            + line("ASR_ENGINE req=1234 engine=deepseek status=ok queue_ms=1 run_ms=325 end_ms=1826"))
        result = metrics.metrics(self.logs)
        self.assertEqual(result["router"][0]["route"], "local_time")
        self.assertEqual(result["router"][0]["model_calls"], 0)
        self.assertEqual(result["asr"], [dict(ts=NOW, ms=1603, provider="local", status="200",
                                              audio_ms=1200, fallback=False, slow="1")])

    def test_bounded_recent_only(self):
        (self.logs / "router.log").write_text(line(ROUTER, -1) + line(ROUTER, 7 * 86400 + 1)
                                              + line(ROUTER, 7 * 86400))
        (self.logs / "asr.log").write_text("".join(line(ASR, age) for age in range(1800)))
        result = metrics.metrics(self.logs)
        self.assertEqual([r["ts"] for r in result["router"]], [NOW - 7 * 86400])
        self.assertEqual(len(result["asr"]), 1500)
        self.assertEqual(result["asr"][-1]["ts"], NOW - 1499)
        with patch.object(metrics, "TAIL_BYTES", 2 * len(line(ASR)) + 5):
            self.assertEqual(len(metrics.metrics(self.logs)["asr"]), 2)

    def test_raw_logs_and_untrusted_labels_do_not_escape(self):
        noisy = ("Private text\n" + line(ROUTER.replace("local", "private").replace("ok", "Private"))
                 + line(JOB.replace("verified", "Private")) + line(ROUTER + " note=Private")
                 + line(WEB.replace("direct", "private")) + line(ROUTER.replace("22", "9" * 2500))
                 + line(ASR) + "2026-14-77 12:00:00 " + ROUTER + "\n")
        (self.logs / "router.log").write_bytes(noisy.encode() + b"\xff" + line(ROUTER).encode())
        (self.logs / "asr.log").write_text(line(ASR.replace("200", "Private")) + line(JOB))
        result = metrics.metrics(self.logs)
        self.assertEqual([r["route"] for r in result["router"]], ["other"])
        self.assertEqual(result["router"][0]["status"], "error")
        self.assertEqual(result["jobs"], [dict(ts=NOW, id=12, status="error")])
        self.assertEqual(result["asr"], [])
        self.assertNotIn("private", str(result).lower())

    def test_missing_symlink_or_directory_is_ignored(self):
        secret = self.logs / "unrelated"
        secret.write_text(line(ROUTER))
        (self.logs / "router.log").symlink_to(secret)
        (self.logs / "asr.log").mkdir()
        self.assertEqual(metrics.metrics(self.logs), dict(router=[], asr=[], jobs=[]))


class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(metrics, "CTL", "/example/voice-ctl"))

    @patch.object(metrics, "CTL", None)
    @patch("admin_metrics.subprocess.run")
    def test_no_control_script_uses_local_listeners(self, run):
        run.side_effect = [subprocess.CompletedProcess([], 0, "p4242\nf5\nn127.0.0.1:8770\n", ""),
                           subprocess.CompletedProcess([], 1, "", "")]
        with patch.dict(metrics.os.environ, HOME_VOICE_ROUTER_BIND="127.0.0.1"):
            self.assertEqual(metrics.services(), [dict(key="router", port=8770, online=True, pid=4242),
                                                  dict(key="asr", port=8769, online=False, pid=None)])
        for call in run.call_args_list:
            self.assertEqual(call.args[0][0], metrics.LSOF)
            self.assertIn(str(metrics.os.getuid()), call.args[0])

    @patch("admin_metrics.subprocess.run")
    def test_collect_partial_results_from_exit_one(self, run):
        output = ("router 127.0.0.1:8770  已监听，PID 91\n"
                  "asr    127.0.0.1:8769  等待启动或重试，端口由其他进程占用，PID 314\n"
                  "日志目录 /unrelated\n")
        run.return_value = subprocess.CompletedProcess([], 1, stdout=output)
        self.assertEqual(metrics.services(), [dict(key="router", port=8770, online=True, pid=91),
                                              dict(key="asr", port=8769, online=False, pid=None)])
        self.assertEqual(run.call_args.args[0], [str(metrics.CTL), "status"])
        self.assertGreater(run.call_args.kwargs["timeout"], 0)

    @patch("admin_metrics.subprocess.run")
    def test_invalid_or_unavailable_output_is_unknown(self, run):
        run.return_value = subprocess.CompletedProcess([], 0, stdout="router 127.0.0.1:8769  已监听，PID 91")
        for error in (None, FileNotFoundError(), subprocess.TimeoutExpired("status", 4)):
            run.side_effect = error
            self.assertTrue(all(row["online"] is None and row["pid"] is None for row in metrics.services()))
