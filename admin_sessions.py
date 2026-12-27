"""手机授权的本地存储。Cookie 只在浏览器中保存，管理界面使用独立的随机编号。"""
from contextlib import closing, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import secrets
import sqlite3
import stat
import unicodedata

from configuration import Invalid

SESSION_TTL = 90 * 86400
MAX_SESSIONS = 12


def _digest(cookie):
    if isinstance(cookie, str) and re.fullmatch(r"[a-zA-Z0-9_-]{43}", cookie):
        return sha256(cookie.encode("ascii")).digest()
    return None


def _labels(agent):
    # 只保留固定分类，不保存完整 User-Agent、IP 或浏览历史。
    ua = agent[:1024].lower()
    device = next((name for token, name in (
        ("ipad", "iPad"), ("iphone", "iPhone"), ("android", "Android"),
        ("macintosh", "Mac"), ("windows", "Windows")) if token in ua), "手机")
    browser = next((name for tokens, name in (
        (("micromessenger/",), "微信"), (("edg/", "edga/", "edgios/"), "Edge"),
        (("firefox/", "fxios/"), "Firefox"), (("chrome/", "crios/"), "Chrome"),
        (("safari/",), "Safari")) if any(t in ua for t in tokens)), "浏览器")
    return device, browser


def _check_private(path, folder=False):
    meta = path.lstat()
    expected = (stat.S_IFDIR | 0o700) if folder else (stat.S_IFREG | 0o600)
    if (meta.st_uid != os.getuid() or meta.st_mode != expected
            or (not folder and meta.st_nlink != 1)):
        raise Invalid("请核对手机授权目录和文件的所有者、类型与权限。")


class SessionStore:
    def __init__(self, directory):
        self.path = Path(directory).absolute() / "sessions.sqlite3"

    @contextmanager
    def _db(self, *, create=False):
        # 只在配对或开启入口时初始化。拒绝链接、共享文件和非当前用户的目录。
        directory = self.path.parent
        try:
            if create:
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                _check_private(directory, folder=True)
                _check_private(self.path)
            except FileNotFoundError:
                if not create:
                    yield None
                    return
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                os.close(fd)
                _check_private(self.path)
            for suffix in ("-journal", "-wal", "-shm"):
                try:
                    _check_private(Path(str(self.path) + suffix))
                except FileNotFoundError:
                    pass
            with closing(sqlite3.connect(self.path.as_uri() + "?mode=rw", uri=True, timeout=0.2)) as db, db:
                db.row_factory = sqlite3.Row
                db.execute("PRAGMA trusted_schema=OFF")
                # 首次建库时进程中断可能留下空文件。重新打开时也完成建表。
                if create or not self.path.stat().st_size:
                    db.execute("""CREATE TABLE IF NOT EXISTS sessions(
                        id TEXT PRIMARY KEY, digest BLOB UNIQUE NOT NULL, name TEXT NOT NULL,
                        browser TEXT NOT NULL, created_at INTEGER NOT NULL, last_seen INTEGER NOT NULL,
                        expires_at INTEGER NOT NULL)""")
                yield db
        except (sqlite3.Error, OSError):
            raise Invalid("手机授权数据库不可用，请检查本机存储和文件权限。") from None

    def prepare(self):
        with self._db(create=True) as db:
            db.execute("SELECT id, digest, name, browser, created_at, last_seen, expires_at FROM sessions LIMIT 0")

    def add(self, old_cookie, agent, now):
        cookie = secrets.token_urlsafe(32)
        sid = secrets.token_hex(16)
        device, browser = _labels(agent)
        with self._db(create=True) as db:
            db.execute("DELETE FROM sessions WHERE expires_at<=? OR digest=?", (now, _digest(old_cookie)))
            db.execute("INSERT INTO sessions VALUES(?,?,?,?,?,?,?)",
                       (sid, _digest(cookie), f"{device} · {sid[:4].upper()}", browser, now, now, now+SESSION_TTL))
            # 与旧版一致，超限时淘汰最早配对的浏览器。同一秒内以插入顺序为准。
            db.execute("""DELETE FROM sessions WHERE rowid NOT IN
                          (SELECT rowid FROM sessions ORDER BY rowid DESC LIMIT ?)""", (MAX_SESSIONS,))
        return cookie

    def lookup(self, cookie, now):
        digest = _digest(cookie)
        if digest is None:
            return None
        with self._db() as db:
            if db is None:
                return None
            row = db.execute("SELECT id, last_seen, created_at, expires_at FROM sessions WHERE digest=?",
                             (digest,)).fetchone()
            if not row:
                return None
            if now >= row["expires_at"]:
                db.execute("DELETE FROM sessions WHERE digest=?", (digest,))
                return None
            if now < row["created_at"] or row["expires_at"] - row["created_at"] != SESSION_TTL:
                return None
            # 刷新访问时间不延长授权。页面加载多次请求，每分钟至多写一次。
            if now - row["last_seen"] >= 60:
                db.execute("UPDATE sessions SET last_seen=? WHERE digest=?", (now, digest))
            return row["id"]

    def list_active(self, now):
        with self._db() as db:
            if db is None:
                return []
            db.execute("DELETE FROM sessions WHERE expires_at<=?", (now,))
            return [dict(row) for row in db.execute("""
                SELECT id,name,browser,created_at,last_seen,expires_at FROM sessions
                WHERE created_at<=? AND expires_at-created_at=? ORDER BY rowid DESC""", (now, SESSION_TTL))]

    def logout(self, cookie):
        with self._db() as db:
            if db is not None:
                db.execute("DELETE FROM sessions WHERE digest=?", (_digest(cookie),))

    def clear(self):
        with self._db() as db:
            if db is not None:
                db.execute("DELETE FROM sessions")

    def edit(self, sid, now, *, remove=False, name=None):
        if not isinstance(sid, str) or not re.fullmatch("[0-9a-f]{32}", sid):
            raise Invalid("请选择有效的配对设备。")
        if not remove:
            if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 32
                    or any(unicodedata.category(c) in ("Cc", "Cs", "Zl", "Zp")
                           or unicodedata.bidirectional(c) in ("LRO", "RLO", "LRE", "RLE", "PDF") for c in name)):
                raise Invalid("请输入 1 到 32 个字符的单行设备名称。")
        with self._db() as db:
            if db is not None:
                if remove:
                    result = db.execute("DELETE FROM sessions WHERE id=? AND expires_at>?", (sid, now))
                else:
                    result = db.execute("UPDATE sessions SET name=? WHERE id=? AND expires_at>?",
                                        (name.strip(), sid, now))
                if result.rowcount:
                    return
            raise Invalid("授权已失效，请重新打开设备列表。")
