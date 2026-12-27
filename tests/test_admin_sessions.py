"""授权仅在临时目录内验证，不访问运行中的后台。"""
from hashlib import sha256
from pathlib import Path
import sqlite3
import tempfile
import unittest

from admin_sessions import MAX_SESSIONS, SESSION_TTL, SessionStore
from configuration import Invalid


class Sessions(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())) / "mobile"
        self.store = SessionStore(self.folder)
        self.now = 1_800_000_000

    def test_missing_store_does_not_enable_or_create_anything(self):
        self.assertEqual(self.store.list_active(self.now), [])
        self.store.clear()
        self.assertFalse(self.folder.exists())

    def test_empty_file_after_interruption_and_corrupt_file(self):
        self.folder.mkdir(mode=0o700)
        path = self.store.path
        path.touch(mode=0o600)
        self.assertEqual(self.store.list_active(self.now), [])
        saved = self.store.add(None, "test", self.now)
        path.write_bytes(b"unreadable fixture")
        with self.assertRaises(Invalid):
            self.store.lookup(saved, self.now)
        self.assertEqual(path.read_bytes(), b"unreadable fixture")

    def test_reject_non_private_or_linked_files(self):
        self.store.prepare()
        path = self.store.path
        self.assertEqual(self.folder.stat().st_mode & 0o777, 0o700)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        for file, unsafe in ((self.folder, 0o755), (path, 0o644)):
            original = file.stat().st_mode & 0o777
            file.chmod(unsafe)
            with self.assertRaises(Invalid):
                self.store.prepare()
            file.chmod(original)
        alias = self.folder / "copy"
        alias.hardlink_to(path)
        with self.assertRaises(Invalid):
            self.store.clear()
        alias.unlink()
        target = path.rename(alias)
        path.symlink_to(target)
        with self.assertRaises(Invalid):
            self.store.prepare()
        old = self.folder.rename(self.folder.with_name("original"))
        self.folder.symlink_to(old, target_is_directory=True)
        with self.assertRaises(Invalid):
            self.store.clear()

    def test_only_digest_and_coarse_labels_persist(self):
        agent = "Android PrivateExample/42 Chrome/111.0 Safari/50"
        cookie = self.store.add(None, agent, self.now)
        record, = self.store.list_active(self.now)
        self.assertEqual(record["browser"], "Chrome")
        self.assertIsNone(self.store.lookup(record["id"], self.now))
        self.assertIsNone(self.store.lookup("非法输入", self.now))
        self.assertNotIn("digest", record)
        self.assertFalse(b"PrivateExample" in self.store.path.read_bytes())
        db = sqlite3.connect(self.store.path)
        self.addCleanup(db.close)
        digest, = db.execute("SELECT digest FROM sessions").fetchone()
        self.assertTrue(digest == sha256(cookie.encode()).digest())
        self.assertFalse(cookie.encode() in self.store.path.read_bytes())

    def test_repair_rotation_and_capacity_survive_reopen(self):
        former = self.store.add(None, "", self.now)
        first = self.store.add(former, "", self.now)
        self.assertIsNone(self.store.lookup(former, self.now))
        self.assertTrue(self.store.lookup(first, self.now))
        self.assertEqual(len(self.store.list_active(self.now)), 1)
        others = [self.store.add(None, "", self.now) for _ in range(MAX_SESSIONS)]
        fresh = SessionStore(self.folder)
        self.assertIsNone(fresh.lookup(first, self.now))
        self.assertEqual(len(fresh.list_active(self.now)), MAX_SESSIONS)
        self.assertTrue(all(fresh.lookup(c, self.now) for c in others))
        fresh.clear()
        self.assertIsNone(self.store.lookup(others[-1], self.now))

    def test_touch_is_throttled_and_never_slides_expiry(self):
        cookie = self.store.add(None, "", self.now)
        for delta in (1, 30, 59, 60, 80):
            self.assertTrue(self.store.lookup(cookie, self.now + delta))
            row, = self.store.list_active(self.now + delta)
            self.assertEqual(row["last_seen"], self.now + (60 if delta >= 60 else 0))
            self.assertEqual(row["expires_at"], self.now + SESSION_TTL)
        self.assertEqual(self.store.list_active(self.now + SESSION_TTL), [])
        self.assertIsNone(SessionStore(self.folder).lookup(cookie, self.now))
