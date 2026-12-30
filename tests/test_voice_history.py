"""Local retention, private storage and deletion semantics, without any running service."""
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from voice_history import DAYS, LIMIT, History, fingerprint


class HistoryStore(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = folder / "private/turns.sqlite3"
        self.store = History(self.path)
        self.peer = "192.0.2.2"

    def test_history_requires_opt_in(self):
        self.hear()
        self.assertIsNone(self.store.begin(self.peer, "打开挂灯"))
        self.assertFalse(self.store.snapshot()["enabled"])
        self.assertEqual(self.store.snapshot()["records"], [])
        self.store.toggle(True)
        self.hear()
        self.assertEqual(len(self.store.snapshot()["records"]), 1)

    def hear(self, text="打开挂灯。", **kwargs):
        self.store.heard(self.peer, text, text, "local", 125, **kwargs)

    def test_limits_permissions_and_restart(self):
        self.store.toggle(True)
        for i in range(LIMIT+2):
            self.hear(str(i))
        snapshot = History(self.path).snapshot()
        self.assertEqual(len(snapshot["records"]), LIMIT)
        self.assertEqual(snapshot["records"][-1]["text"], "2")
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.path.parent.stat().st_mode & 0o777, 0o700)
        self.assertNotIn(self.peer.encode(), self.path.read_bytes())
        self.assertNotIn("link", snapshot["records"][0])
        with patch("voice_history.time.time", return_value=time.time() + DAYS*86400 + 1):
            self.store.prune()
        self.assertEqual(self.store.snapshot()["records"], [])

    def test_storage_rejects_link_or_public_file(self):
        self.path.parent.mkdir(mode=0o700)
        other = self.path.parent/"other"
        other.write_text("untouched")
        self.path.symlink_to(other)
        with self.assertRaises(OSError):
            self.hear()
        self.assertEqual(other.read_text(), "untouched")
        self.path.unlink()
        self.path.touch()
        self.path.chmod(0o644)
        with self.assertRaises(OSError):
            self.hear()

    def test_common_credentials_masked_before_insertion(self):
        self.store.toggle(True)
        question = "我的验证码是六六六八八八"
        self.hear(question)
        turn = self.store.begin(self.peer, question)
        answer = "Bearer fake-example-12345678"
        self.store.finish(turn, answer, "chat", "ok", 111, "done")
        row, = self.store.snapshot()["records"]
        for key in ("text", "answer"):
            self.assertIn("已隐藏", row[key])
        for text in (question, answer):
            self.assertNotIn(text.encode(), self.path.read_bytes())

    def test_no_linking_old_text_or_different_command(self):
        self.store.toggle(True)
        self.hear()
        now = time.time()
        with patch("voice_history.time.time", return_value=now+31):
            self.store.begin(self.peer, "打开挂灯。")
        self.hear()
        self.store.begin(self.peer, "关闭挂灯。")
        rows = self.store.snapshot()["records"]
        self.assertEqual([r["state"] for r in rows], ["thinking","heard","thinking","heard"])
        self.assertNotEqual(fingerprint(self.peer, "打开挂灯"),fingerprint(self.peer, "关闭挂灯"))

    def test_router_punctuation_does_not_replace_transcription(self):
        self.store.toggle(True)
        self.hear()
        self.store.begin(self.peer, "打开挂灯")
        row, = self.store.snapshot()["records"]
        self.assertEqual(row["text"], "打开挂灯。")
        self.assertEqual(row["state"], "thinking")

    def test_clear_pause_and_delete_during_requests(self):
        self.store.toggle(True)
        started = time.time()-1
        self.store.clear()
        self.hear(started=started)
        self.assertFalse(self.store.snapshot()["records"])
        self.hear()
        turn = self.store.begin(self.peer, "打开挂灯")
        self.store.remove(turn)
        other = self.store.begin(self.peer, "关闭挂灯")
        self.assertNotEqual(other,turn)
        self.store.finish(turn, "迟到的结果", "local", "ok", 30, "done")
        self.store.toggle(False)
        self.assertFalse(History(self.path).snapshot()["enabled"])
        self.store.toggle(True)
        self.store.finish(other,"同样不应写入","local","ok",7,"done")
        row, = self.store.snapshot()["records"]
        self.assertEqual(row["answer"], "")
        self.store.clear()
        self.assertTrue(self.store.snapshot()["enabled"])
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM turns").fetchone()[0],0)
