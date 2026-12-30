"""本机对话记录。仅保存识别结果和交给音箱的回复，不参与路由或模型上下文。"""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import unicodedata

DATABASE = Path.home() / ".local/share/home-voice-router/history/voice-history.sqlite3"
DAYS, LIMIT = 7, 200
REPORT_WINDOW = 600
TRACE = re.compile(r"[0-9a-f]{32}")
PLAYBACK_STATES = {"started", "returned", "synthesis", "audio", "player", "interrupted", "failed"}
STAGES = ("llm_ms", "web_ms", "ha_ms", "write_ms", "verify_ms")
TIMES = (*STAGES, "native_ms", "before_play_ms", "total_ms", "tts_ms", "prepare_ms", "play_ms")


def valid_report(event):
    if type(event) is not dict or event.keys() != {
        "turn_id", "state", "elapsed_ms", "tts_ms", "prepare_ms", "play_ms", "code"
    }:
        return False
    key, state, code = event["turn_id"], event["state"], event["code"]
    if not (isinstance(key, str) and TRACE.fullmatch(key) and isinstance(state, str)
            and state in PLAYBACK_STATES):
        return False
    if code is not None and (type(code) is not int or not 0 <= code <= 255):
        return False
    elapsed, tts = event["elapsed_ms"], event["tts_ms"]
    prepare, play = event["prepare_ms"], event["play_ms"]
    if type(elapsed) is not int or type(tts) is not int or not 0 <= tts <= elapsed <= REPORT_WINDOW * 1000:
        return False
    if any(ms is not None and (type(ms) is not int or ms < 0) for ms in (prepare, play)):
        return False
    if (prepare or 0) + (play or 0) > tts:
        return False
    if state == "started":
        return not tts and code is None and prepare is None and play is None
    if state in ("synthesis", "audio") and play is not None:
        return False
    return (code == 0) == (state == "returned")


def speaker_key(peer, turn_id):
    if peer and isinstance(turn_id, str) and TRACE.fullmatch(turn_id):
        # Scope the opaque id to the same HTTP peer. Never expose either in the admin API.
        return hashlib.sha256((peer + "\0" + turn_id).encode()).digest()


def record(row, now):
    item = dict(row)
    item["timings"] = {k: val for k in TIMES if (val := item.pop(k)) is not None}
    item["playback"] = item["playback"] or "none"
    last = item.pop("reported")
    if last and ((item["playback"] == "pending" and now-last > 20)
                 or (item["playback"] == "started" and now-last > 180)):
        item["playback"] = "missing"
    return {**item, "slow": bool(item["slow"]), "fallback": bool(item["fallback"])}


# 不收集认证头、系统提示、工具内容或音频。再遮挡正文里常见的口令格式。
SECRET = re.compile(r"密码|验证码|动态码|口令|密钥|令牌|私钥|password|passcode|api[ _-]?key|"
                    r"\bbearer\s+\S+|\bsk-[a-z0-9_-]{12,}|\b(?:token|secret)\s*[:=]|"
                    r"\beyJ[\w-]+\.[\w-]+\.[\w-]+", re.I)


def display(text, limit):
    if not isinstance(text, str):
        return ""
    if SECRET.search(unicodedata.normalize("NFKC", text)):
        return "〔可能含有敏感信息，已隐藏〕"
    return text if len(text) <= limit else text[:limit] + "…〔过长已截断〕"


def fingerprint(peer, text, call=""):
    # The speaker sends the current text in both requests, with no shared turn ID.
    # Only ignore whitespace and sentence-final punctuation, never fuzzy-match a device name.
    normalized = unicodedata.normalize("NFC", text).strip().rstrip("。.!！?？")
    parts = (peer, normalized or text, call)
    if not peer or not text or any("\0" in part for part in parts):
        return None
    return hashlib.sha256("\0".join(parts).encode()).digest()


class History:
    def __init__(self, path=DATABASE):
        self.path = Path(path)

    @contextmanager
    def transaction(self):
        # Short per-operation connections work across ASR, Router and the admin process.
        folder = self.path.parent
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        info = folder.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise OSError("private history directory required")
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_nlink != 1 or info.st_mode & 0o077):
                raise OSError("private history database required")
        finally:
            os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=0.06)) as db, db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA secure_delete=ON")
            db.execute("PRAGMA foreign_keys=ON")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("BEGIN IMMEDIATE")
            db.execute("""CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, cutoff REAL NOT NULL)""")
            db.execute("INSERT OR IGNORE INTO settings VALUES (1,0,0)")
            db.execute("""CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, state TEXT NOT NULL,
                text TEXT NOT NULL, answer TEXT NOT NULL DEFAULT '', provider TEXT,
                asr_ms INTEGER, router_ms INTEGER, route TEXT, outcome TEXT,
                slow INTEGER NOT NULL DEFAULT 0, fallback INTEGER NOT NULL DEFAULT 0, link BLOB)""")
            # The original turns table remains readable by older services during upgrades.
            db.execute("""CREATE TABLE IF NOT EXISTS turn_metrics (
                turn INTEGER PRIMARY KEY REFERENCES turns(id) ON DELETE CASCADE, speaker_key BLOB UNIQUE,
                native_start REAL, reported REAL, playback TEXT, playback_code INTEGER,
                llm_ms INTEGER, web_ms INTEGER, ha_ms INTEGER, write_ms INTEGER, verify_ms INTEGER,
                native_ms INTEGER, before_play_ms INTEGER, total_ms INTEGER, tts_ms INTEGER,
                prepare_ms INTEGER, play_ms INTEGER)""")
            # Old versions have foreign keys disabled. Clean up after a rollback, too.
            db.execute("DELETE FROM turn_metrics WHERE turn NOT IN (SELECT id FROM turns)")
            now = time.time()
            db.execute("DELETE FROM turns WHERE ts <= ?", (now - DAYS*86400,))
            db.execute("UPDATE turns SET link=NULL WHERE link IS NOT NULL AND ts < ?", (now-120,))
            yield db, now

    @staticmethod
    def allowed(db, started):
        enabled, cutoff = db.execute("SELECT enabled, cutoff FROM settings").fetchone()
        return enabled and (started is None or started > cutoff)

    @staticmethod
    def trim(db):
        db.execute("DELETE FROM turns WHERE id IN (SELECT id FROM turns ORDER BY id DESC LIMIT -1 OFFSET ?)",
                   (LIMIT,))

    def heard(self, peer, text, delivered, provider, elapsed, *, slow=False, fallback=False, started=None,
              turn_id=None):
        state = "asr_error" if provider is None else ("heard" if delivered else "empty")
        link = fingerprint(peer, delivered) if delivered else None
        key = speaker_key(peer, turn_id)
        if turn_id is not None and key is None:
            return
        with self.transaction() as (db, now):
            if not self.allowed(db, started):
                return
            if key is not None and db.execute("SELECT 1 FROM turn_metrics WHERE speaker_key=?", (key,)).fetchone():
                return
            if link is not None and key is None:
                # Do not let an older, identical phrase claim a later request.
                db.execute("""UPDATE turns SET link=NULL WHERE state='heard' AND link=?
                            AND id NOT IN (SELECT turn FROM turn_metrics WHERE speaker_key IS NOT NULL)""", (link,))
            turn = db.execute("""INSERT INTO turns(ts,state,text,provider,asr_ms,slow,fallback,link)
                                 VALUES(?,?,?,?,?,?,?,?)""",
                              (now, state, display(text, 4096), provider, elapsed, int(slow), int(fallback), link)).lastrowid
            if key is not None:
                db.execute("INSERT INTO turn_metrics(turn,speaker_key) VALUES(?,?)", (turn, key))
            self.trim(db)

    def begin(self, peer, text, *, call="", started=None, turn_id=None):
        """Claim the matching transcription before model work, never by completion order."""
        link = fingerprint(peer, text, call)
        key = speaker_key(peer, turn_id)
        if turn_id is not None and key is None:
            return None
        with self.transaction() as (db, now):
            if not self.allowed(db, started):
                return None
            if call:
                rows = db.execute("""SELECT id FROM turns LEFT JOIN turn_metrics ON id=turn
                                     WHERE state IN ('native','ended') AND speaker_key IS ?
                                     AND link=? AND ts>=?""", (key, link, now-120)).fetchall()
                # No matching original request, or an ambiguous tool ID. Never recreate a deleted turn.
                if len(rows) != 1:
                    return None
            else:
                rows = db.execute("""SELECT id FROM turns LEFT JOIN turn_metrics ON id=turn
                                     WHERE state='heard' AND speaker_key IS ? AND link=? AND ts>=?
                                     ORDER BY id DESC LIMIT 1""", (key, link, now-30)).fetchall()
            if rows:
                turn = rows[0]["id"]
                db.execute("UPDATE turns SET state='thinking',link=NULL WHERE id=?", (turn,))
                if call:
                    arrived = now if started is None else started
                    db.execute("""UPDATE turn_metrics SET native_ms=COALESCE(native_ms,0)+
                                  CAST(round((?-native_start)*1000) AS INTEGER), native_start=NULL
                                  WHERE turn=? AND native_start BETWEEN ? AND ?""",
                               (arrived, turn, arrived-120, arrived))
            elif key is not None:
                # Never recreate a deleted/paused turn or fall back to another identical utterance.
                return None
            else:
                turn = db.execute("INSERT INTO turns(ts,state,text) VALUES(?, 'thinking', ?)",
                                  (now, display(text, 4096))).lastrowid
                self.trim(db)
            return turn

    def finish(self, turn, answer, route, outcome, elapsed, state, *, next_link=None, durations=None):
        # Never upsert: deleted, paused or expired rows must not come back from a late worker.
        with self.transaction() as (db, now):
            if self.allowed(db, None):
                changed = db.execute("""UPDATE turns SET answer=?,route=?,outcome=?,router_ms=COALESCE(router_ms,0)+?,
                                        state=?,link=? WHERE id=? AND state='thinking'""",
                                     (display(answer, 8192), route, outcome, elapsed, state, next_link, turn))
                if not changed.rowcount:
                    return
                db.execute("INSERT OR IGNORE INTO turn_metrics(turn) VALUES(?)", (turn,))
                db.execute("UPDATE turn_metrics SET native_start=? WHERE turn=?", (now if next_link else None, turn))
                if state == "done" and answer.strip():
                    db.execute("""UPDATE turn_metrics SET playback='pending', reported=?
                                  WHERE turn=? AND speaker_key IS NOT NULL""", (now, turn))
                # Accumulate first and final native-tool calls into a single turn.
                for field in STAGES:
                    value = (durations or {}).get(field)
                    if type(value) is int and value >= 0:
                        db.execute(f"UPDATE turn_metrics SET {field}=COALESCE({field},0)+? WHERE turn=?", (value, turn))

    def playback(self, peer, event):
        if not valid_report(event):
            return
        key = speaker_key(peer, event["turn_id"])
        if key is None:
            return
        with self.transaction() as (db, now):
            if not self.allowed(db, None):
                return
            # The terminal event may outrun 'started'. It wins once, even if duplicates arrive later.
            row = db.execute("""SELECT turn, playback FROM turn_metrics JOIN turns ON turns.id=turn
                              WHERE speaker_key=? AND state='done' AND playback IN ('pending','started')
                              AND ts BETWEEN ? AND ?""", (key, now-REPORT_WINDOW, now)).fetchone()
            if not row:
                return
            state = event["state"]
            if state == "started":
                if row["playback"] == "pending":
                    db.execute("UPDATE turn_metrics SET playback='started', reported=? WHERE turn=?", (now,row["turn"]))
                return
            elapsed, tts, prepare, play = (event[k] for k in ("elapsed_ms","tts_ms","prepare_ms","play_ms"))
            before = elapsed-tts+prepare if prepare is not None and play is not None else None
            db.execute("""UPDATE turn_metrics SET playback=?,playback_code=?,total_ms=?,tts_ms=?,
                          prepare_ms=?,play_ms=?,before_play_ms=?,reported=? WHERE turn=?""",
                       (state, event["code"], elapsed, tts, prepare, play, before, now, row["turn"]))

    def prune(self):
        with self.transaction():
            pass

    def snapshot(self):
        with self.transaction() as (db, now):
            enabled = bool(self.allowed(db, None))
            rows = db.execute("""SELECT id, CAST(ts AS INTEGER) AS ts, text, answer, provider, asr_ms,
                                 router_ms, route, outcome, state, slow, fallback, playback, playback_code, reported,
                                 llm_ms, web_ms, ha_ms, write_ms, verify_ms, native_ms, before_play_ms,
                                 total_ms, tts_ms, prepare_ms, play_ms
                                 FROM turns LEFT JOIN turn_metrics ON id=turn ORDER BY id DESC LIMIT ?""", (LIMIT,)).fetchall()
        return dict(ts=int(now), enabled=enabled, days=DAYS, limit=LIMIT,
                    records=[record(r, now) for r in rows])

    def clear(self):
        with self.transaction() as (db, now):
            db.execute("UPDATE settings SET cutoff=?", (now,))
            db.execute("DELETE FROM turns")

    def remove(self, id):
        if type(id) is not int or not 0 < id < 2**63:
            raise ValueError("invalid turn")
        with self.transaction() as (db, _):
            db.execute("DELETE FROM turns WHERE id=?", (id,))

    def toggle(self, enabled):
        if type(enabled) is not bool:
            raise ValueError("invalid mode")
        with self.transaction() as (db, now):
            if enabled != bool(self.allowed(db, None)):
                db.execute("UPDATE settings SET enabled=?, cutoff=?", (int(enabled), now))
                db.execute("UPDATE turns SET link=NULL, state=CASE WHEN state='thinking' THEN 'heard' ELSE state END")
                db.execute("""UPDATE turn_metrics SET playback='missing', reported=NULL
                              WHERE playback IN ('pending','started')""")
