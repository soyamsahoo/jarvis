"""memory/episodes.py — what was said, searchable, on this machine.

WHY THIS EXISTS
    `long_term.json` holds facts: your name, your projects, your preferences.
    It has never held a conversation. So "what did we decide about the render
    last week?" could only be answered by guessing, and every session started
    with the assistant knowing the conclusions but not the reasoning.

    This module is the missing half: an append-only log of user and assistant
    turns in SQLite, indexed with FTS5 so a keyword search returns the moment
    something was said rather than scanning every row in Python.

WHY SQLITE AND NOT A JSON FILE
    A year of conversation is tens of thousands of turns. Loading that into a
    list to search it would cost more than the model call it is trying to save.
    SQLite is in the standard library, handles concurrent reads while one
    writer appends, and FTS5 gives ranked results with no extra package.

WHAT IS NOT STORED
    Audio, tool arguments, screenshots. Only the text the user and the
    assistant already see in the conversation log, capped at 2000 characters
    per turn. The database lives beside long_term.json and never leaves the
    machine. Retention is bounded (180 days, 50k turns) so it cannot grow
    without limit.

THREADING
    `record()` is called on the asyncio loop and must not block it, so writes
    go through a queue to one daemon writer thread. `search()` and `recent()`
    open their own read-only connections; WAL mode lets them read while the
    writer appends. `flush()` exists for tests and shutdown.
"""
from __future__ import annotations

import os
import queue
import re
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = _BASE_DIR / "memory" / "episodes.db"

MAX_TURN_CHARS = 2000
RETENTION_DAYS = 180
MAX_TURNS = 50_000
_BATCH_HINT = 50

_SESSION = ""
_LOCK = threading.Lock()
_WRITER: "_Writer | None" = None


def _db_path() -> Path:
    return DB_PATH


def _connect(writer: bool = False) -> sqlite3.Connection:
    path = _db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=5)
    if writer:
        # WAL is a property of the database file, so it is set once by the
        # writer. Readers only need the connection; asking for the journal mode
        # on every read would take a write lock just to answer a question.
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("PRAGMA synchronous=NORMAL")
    return con


def _create_schema(con: sqlite3.Connection) -> bool:
    """Create tables; return True when FTS5 is available.

    FTS5 ships with the sqlite3 in CPython on Windows, macOS and most Linux
    builds, but a distribution can compile it out. Falling back to LIKE keeps
    search working, just slower — a missing index must not cost the feature.
    """
    con.executescript(
        """
        CREATE TABLE IF NOT EXISTS turns (
            id      INTEGER PRIMARY KEY AUTOINCREMENT,
            ts      REAL    NOT NULL,
            session TEXT    NOT NULL DEFAULT '',
            role    TEXT    NOT NULL,
            text    TEXT    NOT NULL
        );
        CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts);
        """
    )
    try:
        con.executescript(
            """
            CREATE VIRTUAL TABLE IF NOT EXISTS turns_fts
                USING fts5(text, content='turns', content_rowid='id');

            CREATE TRIGGER IF NOT EXISTS turns_ai AFTER INSERT ON turns BEGIN
                INSERT INTO turns_fts(rowid, text) VALUES (new.id, new.text);
            END;

            CREATE TRIGGER IF NOT EXISTS turns_ad AFTER DELETE ON turns BEGIN
                INSERT INTO turns_fts(turns_fts, rowid, text)
                VALUES ('delete', old.id, old.text);
            END;
            """
        )
        return True
    except sqlite3.OperationalError:
        return False


def new_session() -> str:
    """Start a labelled session and return its id."""
    global _SESSION
    _SESSION = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]
    return _SESSION


def session_id() -> str:
    global _SESSION
    if not _SESSION:
        new_session()
    return _SESSION


def _clean(text: str) -> str:
    text = str(text or "").strip()
    if len(text) > MAX_TURN_CHARS:
        text = text[:MAX_TURN_CHARS - 3] + "..."
    return text


class _Writer(threading.Thread):
    def __init__(self) -> None:
        super().__init__(daemon=True, name="episodes-writer")
        self.q: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.error = ""
        self._con: sqlite3.Connection | None = None
        self._fts = False
        self._seen = 0

    def run(self) -> None:
        try:
            self._con = _connect(writer=True)
            self._fts = _create_schema(self._con)
            self._con.commit()
        except Exception as e:                     # disk full, permissions
            self.error = str(e)
            self.ready.set()
            return
        self.ready.set()

        while True:
            item = self.q.get()
            if item is None:
                self.q.task_done()
                break
            try:
                self._insert(item)
            except Exception as e:
                self.error = str(e)
            finally:
                self.q.task_done()
        try:
            if self._con is not None:
                self._con.commit()
                self._con.close()
        except Exception:
            pass

    def _insert(self, item: tuple) -> None:
        assert self._con is not None
        ts, session, role, text = item
        self._con.execute(
            "INSERT INTO turns(ts, session, role, text) VALUES (?,?,?,?)",
            (ts, session, role, text),
        )
        self._seen += 1
        if self._seen % _BATCH_HINT == 0:
            self._con.commit()
            self._prune()
        else:
            # Commit each turn anyway: a crash should lose at most the sentence
            # being spoken, not the last fifty exchanges.
            self._con.commit()

    def _prune(self) -> None:
        assert self._con is not None
        cutoff = time.time() - RETENTION_DAYS * 86400
        self._con.execute("DELETE FROM turns WHERE ts < ?", (cutoff,))
        count = self._con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
        if count > MAX_TURNS:
            extra = count - MAX_TURNS
            self._con.execute(
                "DELETE FROM turns WHERE id IN "
                "(SELECT id FROM turns ORDER BY id LIMIT ?)", (extra,))
        self._con.commit()


def _writer() -> _Writer:
    global _WRITER
    with _LOCK:
        if _WRITER is None or not _WRITER.is_alive():
            w = _Writer()
            w.start()
            w.ready.wait(timeout=2)
            _WRITER = w
        return _WRITER


def start() -> None:
    """Open the database before the first turn, off the conversation path."""
    _writer()


def record(role: str, text: str, session: str = "", ts: float | None = None) -> None:
    """Append one turn. Returns immediately; a writer thread does the disk I/O."""
    text = _clean(text)
    if not text:
        return
    role = "user" if str(role).lower().startswith("u") else "assistant"
    item = (float(ts if ts is not None else time.time()),
            session or session_id(), role, text)
    try:
        _writer().q.put_nowait(item)
    except Exception:
        # A conversation must never fail because its log did.
        pass


def flush(timeout: float = 5.0) -> None:
    """Wait until everything queued so far has been written."""
    w = _WRITER
    if w is None:
        return
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if w.q.unfinished_tasks == 0:
            return
        time.sleep(0.01)


def shutdown() -> None:
    """Flush and stop the writer. Safe to call more than once."""
    global _WRITER
    w = _WRITER
    if w is None:
        return
    try:
        w.q.put(None)
        w.join(timeout=5)
    except Exception:
        pass
    _WRITER = None


# ── reading ──────────────────────────────────────────────────────────────────

def _fts_query(query: str) -> str:
    """Turn free text into a safe FTS5 AND query.

    The user's words go through a whitelist of letters and digits, so no FTS5
    operator (`NEAR`, `^`, `-`, quotes) can be injected by saying it. Each term
    gets a prefix star, which is what makes "rend" find "render".
    """
    words = re.findall(r"[^\W_]+", str(query or "").lower(), re.UNICODE)
    words = [w for w in words if len(w) > 1][:12]
    return " AND ".join(f"{w}*" for w in words)


def _like_terms(query: str) -> list[str]:
    words = re.findall(r"[^\W_]+", str(query or "").lower(), re.UNICODE)
    return [w for w in words if len(w) > 1][:12]


def _has_fts(con: sqlite3.Connection) -> bool:
    try:
        row = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='turns_fts'"
        ).fetchone()
        return bool(row)
    except Exception:
        return False


def _rows(con: sqlite3.Connection, sql: str, args: tuple) -> list[dict]:
    return [{
        "ts": ts, "role": role, "text": text, "session": session or "",
        "time": datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M"),
    } for ts, role, text, session in con.execute(sql, args)]


def search(query: str, limit: int = 8, days: float | None = None) -> list[dict]:
    """Newest-relevant-first turns matching every word in `query`."""
    limit = max(1, min(50, int(limit or 8)))
    since = time.time() - float(days) * 86400 if days else 0.0
    con = _connect()
    try:
        fts = _fts_query(query)
        if not fts:
            return recent(limit, days=days)
        if _has_fts(con):
            try:
                sql = (
                    "SELECT t.ts, t.role, t.text, t.session FROM turns_fts "
                    "JOIN turns t ON t.id = turns_fts.rowid "
                    "WHERE turns_fts MATCH ? AND t.ts >= ? "
                    "ORDER BY bm25(turns_fts), t.ts DESC LIMIT ?"
                )
                return _rows(con, sql, (fts, since, limit))
            except sqlite3.OperationalError:
                pass                              # malformed query, use LIKE
        terms = _like_terms(query)
        if not terms:
            return []
        where = " AND ".join("lower(text) LIKE ?" for _ in terms)
        args = tuple(f"%{t}%" for t in terms) + (since, limit)
        return _rows(con, f"SELECT ts, role, text, session FROM turns WHERE {where} "
                          f"AND ts >= ? ORDER BY ts DESC LIMIT ?", args)
    except Exception:
        return []
    finally:
        con.close()


def recent(limit: int = 10, days: float | None = None) -> list[dict]:
    limit = max(1, min(100, int(limit or 10)))
    since = time.time() - float(days) * 86400 if days else 0.0
    try:
        con = _connect()
        try:
            return _rows(con, "SELECT ts, role, text, session FROM turns WHERE ts >= ? "
                              "ORDER BY ts DESC LIMIT ?", (since, limit))
        finally:
            con.close()
    except Exception:
        return []


def after_id(last_id: int = 0, limit: int = 1000) -> list[dict]:
    """Turns with id greater than `last_id`, oldest first.

    This is the feed the overnight consolidation reads: it needs to know
    exactly where it stopped, and a timestamp is not an identity — two turns
    can share a clock tick. The AUTOINCREMENT id is.
    """
    try:
        last_id = max(0, int(last_id or 0))
    except (TypeError, ValueError):
        last_id = 0
    limit = max(1, min(5000, int(limit or 1000)))
    try:
        con = _connect()
        try:
            rows = con.execute(
                "SELECT id, ts, session, role, text FROM turns "
                "WHERE id > ? ORDER BY id LIMIT ?", (last_id, limit)
            ).fetchall()
        finally:
            con.close()
    except Exception:
        return []
    return [{
        "id": int(r[0]),
        "ts": float(r[1]),
        "session": r[2] or "",
        "role": r[3] or "",
        "text": r[4] or "",
        "time": datetime.fromtimestamp(float(r[1])).strftime("%Y-%m-%d %H:%M"),
    } for r in rows]


def stats() -> dict:
    try:
        con = _connect()
        try:
            count = con.execute("SELECT COUNT(*) FROM turns").fetchone()[0]
            row = con.execute("SELECT MIN(ts), MAX(ts) FROM turns").fetchone()
            return {"turns": count, "oldest": row[0], "newest": row[1],
                    "path": str(_db_path())}
        finally:
            con.close()
    except Exception as e:
        return {"turns": 0, "error": str(e), "path": str(_db_path())}


def format_rows(rows: list[dict], header: str = "") -> str:
    """The tool-facing rendering: one block per exchange, readable aloud."""
    if not rows:
        return ""
    lines = []
    if header:
        lines.append(header)
    for r in rows:
        who = "You" if r["role"] == "user" else "JARVIS"
        text = r["text"].replace("\n", " ").strip()
        if len(text) > 300:
            text = text[:297] + "..."
        lines.append(f"[{r['time']}] {who}: {text}")
    return "\n".join(lines)
