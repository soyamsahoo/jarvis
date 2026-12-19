"""core/workspace.py — where you worked, without ever watching what you did.

WHY THIS EXISTS
    core/awareness.py knows the window in front of the user right now, in
    memory only. That answers "what am I doing?" but not "what did I work on
    this morning?" or "where did yesterday go?". This module turns the
    foreground app/title into a durable timeline of spans (app, title, start,
    end) so the morning briefing and the nightly consolidation can summarise
    the day from facts instead of guessing.

Privacy is the first check, not a filter afterwards:
    Every observation goes through core.privacy.is_private(app, title) BEFORE
    a span is opened or stored. A banking tab, a password manager or an
    incognito window closes the previous span and records nothing — the
    title never reaches the database, not even as a redacted row. The check
    runs again at write time in case the blacklist changed mid-span.

WHAT IS STORED
    Only the application name and window title the OS already reports for the
    foreground window, with second-resolution timestamps, in
    memory/workspace.db. No keystrokes, no clipboard, no screenshots, no URL
    extraction beyond what the title already contains. Retention is bounded
    (30 days, 120k spans) so it cannot grow without limit.

THREADING
    One daemon thread polls awareness.snapshot() every few seconds (the
    snapshot reads a cache — it never touches the OS). All database access is
    under one lock with short-lived connections; WAL lets readers run while a
    span is written.
"""
from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path

from core import privacy

_BASE = Path(__file__).resolve().parent.parent
DB_PATH = _BASE / "memory" / "workspace.db"

POLL_SECONDS = 3.0
MIN_SPAN_SECONDS = 2.0      # shorter flickers (alt-tab, tooltips) are not "work"
GAP_SECONDS = 90.0          # a poll gap this long means sleep/suspend: stop at the last tick
RETENTION_DAYS = 30
MAX_SPANS = 120_000
TITLE_MAX = 240

_SCHEMA = """
CREATE TABLE IF NOT EXISTS spans (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    app     TEXT    NOT NULL,
    title   TEXT    NOT NULL DEFAULT '',
    start   REAL    NOT NULL,
    end     REAL    NOT NULL,
    seconds REAL    NOT NULL
);
CREATE INDEX IF NOT EXISTS spans_start ON spans(start);
CREATE INDEX IF NOT EXISTS spans_app ON spans(app);
"""

_lock = threading.RLock()


def _friendly(app: str) -> str:
    """The display name the rest of the app uses (Visual Studio Code, Chrome…)."""
    try:
        from core import awareness
        return awareness._app_name(app)
    except Exception:
        raw = str(app or "").strip()
        return raw[:-4] if raw.lower().endswith(".exe") else (raw or "Desktop")


def _short_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0.0))
    minutes = int(seconds // 60)
    if minutes < 1:
        return f"{int(seconds)}s"
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h" if not minutes else f"{hours}h{minutes:02d}m"


class Journal:
    """The span store. One instance owns one SQLite file."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = Path(path or DB_PATH)
        self._lock = threading.RLock()
        self._current: dict | None = None
        self._last_tick = 0.0

    # ── storage ──────────────────────────────────────────────────────────────
    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        con = sqlite3.connect(str(self.path), timeout=10)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
        except sqlite3.Error:
            pass
        return con

    def _ensure(self, con: sqlite3.Connection) -> None:
        con.executescript(_SCHEMA)

    def _exists(self) -> bool:
        """Reads check this first so opening a summary never creates an
        empty database file as a side effect."""
        try:
            return self.path.exists()
        except OSError:
            return False

    def _insert(self, app: str, title: str, start: float, end: float,
                seconds: float) -> None:
        try:
            with self._lock:
                con = self._connect()
                try:
                    self._ensure(con)
                    con.execute(
                        "INSERT INTO spans(app, title, start, end, seconds) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (app, title, float(start), float(end), round(seconds, 2)),
                    )
                    con.commit()
                finally:
                    con.close()
        except Exception as e:
            print(f"[Workspace] span not stored: {e}")

    def prune(self, now: float | None = None) -> int:
        now = time.time() if now is None else float(now)
        cutoff = now - RETENTION_DAYS * 86400
        try:
            with self._lock:
                con = self._connect()
                try:
                    self._ensure(con)
                    cur = con.execute("DELETE FROM spans WHERE end < ?", (cutoff,))
                    removed = int(cur.rowcount or 0)
                    count = con.execute("SELECT COUNT(*) FROM spans").fetchone()[0]
                    if count > MAX_SPANS:
                        extra = count - MAX_SPANS
                        cur = con.execute(
                            "DELETE FROM spans WHERE id IN "
                            "(SELECT id FROM spans ORDER BY id LIMIT ?)", (extra,))
                        removed += int(cur.rowcount or 0)
                    con.commit()
                    return removed
                finally:
                    con.close()
        except Exception:
            return 0

    # ── observation ──────────────────────────────────────────────────────────
    def _close(self, end_ts: float) -> None:
        cur, self._current = self._current, None
        if not cur:
            return
        seconds = float(end_ts) - float(cur["start"])
        if seconds < MIN_SPAN_SECONDS:
            return
        # Re-check at write time: the blacklist may have been updated mid-span.
        if privacy.is_private(cur["app"], cur["title"]):
            return
        self._insert(cur["app"], cur["title"], cur["start"], end_ts, seconds)

    def observe(self, snapshot: dict, now: float | None = None) -> str:
        """Fold one awareness snapshot in. Returns what happened (for tests).

        Events: "open" (a new span), "same", "idle", "private", "gap", "error".
        Never raises — a perception layer must not take the app down.
        """
        snap = snapshot if isinstance(snapshot, dict) else {}
        now = time.time() if now is None else float(now)
        app = " ".join(str(snap.get("app") or "").split())[:80]
        title = " ".join(str(snap.get("title") or "").split())[:TITLE_MAX]
        available = bool(snap.get("available", bool(app or title)))
        foreground = bool(snap.get("foreground", True))
        idle = bool(snap.get("is_idle"))
        event = "same"
        try:
            with self._lock:
                prev_tick = self._last_tick
                self._last_tick = now

                # The machine slept or the sampler stalled: close the old span
                # at the last moment we actually saw it, not at "now".
                if prev_tick and now - prev_tick > GAP_SECONDS:
                    self._close(prev_tick)
                    event = "gap"

                if not app:
                    self._close(now)
                    return event if self._current is None else "idle"

                if privacy.is_private(app, title):
                    self._close(now)
                    return "private"

                active = available and foreground and not idle
                if not active:
                    had = self._current is not None
                    self._close(now)
                    return "idle" if had else event

                cur = self._current
                if cur and cur["app"] == app and cur["title"] == title:
                    return event
                self._close(now)
                self._current = {"app": app, "title": title, "start": now}
                return "open"
        except Exception as e:
            print(f"[Workspace] observe failed: {e}")
            return "error"

    def flush(self, now: float | None = None) -> None:
        """Close the open span now — stop, shutdown, or a manual checkpoint."""
        now = time.time() if now is None else float(now)
        with self._lock:
            self._close(now)
            self._last_tick = 0.0

    # ── reading ──────────────────────────────────────────────────────────────
    def summary_since(self, since_ts: float, until_ts: float | None = None,
                      top: int = 6) -> list[dict]:
        """Time per application between two moments, largest first, with the
        top window titles per app. Empty list on any error."""
        since = float(since_ts)
        until = float(until_ts if until_ts is not None else time.time() + 1.0)
        top = max(1, min(20, int(top or 6)))
        if not self._exists():
            return []
        try:
            with self._lock:
                con = self._connect()
                try:
                    self._ensure(con)
                    apps = con.execute(
                        "SELECT app, SUM(seconds) AS secs FROM spans "
                        "WHERE end > ? AND start < ? GROUP BY app "
                        "ORDER BY secs DESC LIMIT ?",
                        (since, until, top),
                    ).fetchall()
                    out: list[dict] = []
                    for row in apps:
                        titles = con.execute(
                            "SELECT title, SUM(seconds) AS secs FROM spans "
                            "WHERE end > ? AND start < ? AND app = ? AND title != '' "
                            "GROUP BY title ORDER BY secs DESC LIMIT 3",
                            (since, until, row["app"]),
                        ).fetchall()
                        top_titles = [{
                            "title": (" ".join(str(t["title"]).split()))[:80],
                            "seconds": round(float(t["secs"] or 0.0), 1),
                        } for t in titles if float(t["secs"] or 0.0) >= MIN_SPAN_SECONDS]
                        out.append({
                            "app": row["app"],
                            "name": _friendly(row["app"]),
                            "seconds": round(float(row["secs"] or 0.0), 1),
                            "titles": top_titles,
                        })
                    return out
                finally:
                    con.close()
        except Exception:
            return []

    def recent(self, limit: int = 20) -> list[dict]:
        limit = max(1, min(200, int(limit or 20)))
        if not self._exists():
            return []
        try:
            with self._lock:
                con = self._connect()
                try:
                    self._ensure(con)
                    rows = con.execute(
                        "SELECT app, title, start, end, seconds FROM spans "
                        "ORDER BY start DESC LIMIT ?", (limit,)).fetchall()
                finally:
                    con.close()
            return [{
                "app": r["app"], "name": _friendly(r["app"]), "title": r["title"],
                "start": float(r["start"]), "end": float(r["end"]),
                "seconds": float(r["seconds"]),
                "time": datetime.fromtimestamp(float(r["start"])).strftime("%Y-%m-%d %H:%M"),
            } for r in rows]
        except Exception:
            return []

    def stats(self) -> dict:
        if not self._exists():
            return {"spans": 0, "seconds": 0.0, "first": 0.0, "last": 0.0,
                    "path": str(self.path)}
        try:
            with self._lock:
                con = self._connect()
                try:
                    self._ensure(con)
                    row = con.execute(
                        "SELECT COUNT(*), COALESCE(SUM(seconds), 0), MIN(start), MAX(end) "
                        "FROM spans").fetchone()
                finally:
                    con.close()
            return {"spans": int(row[0]), "seconds": round(float(row[1]), 1),
                    "first": float(row[2]) if row[2] is not None else 0.0,
                    "last": float(row[3]) if row[3] is not None else 0.0,
                    "path": str(self.path)}
        except Exception as e:
            return {"spans": 0, "seconds": 0.0, "first": 0.0, "last": 0.0,
                    "path": str(self.path), "error": str(e)}


# ── module-level journal (what main.py starts) ───────────────────────────────

_journal: Journal | None = None


def journal() -> Journal:
    global _journal
    with _lock:
        if _journal is None:
            _journal = Journal(DB_PATH)
        return _journal


def observe(snapshot: dict, now: float | None = None) -> str:
    return journal().observe(snapshot, now)


def flush(now: float | None = None) -> None:
    journal().flush(now)


def summary_since(since_ts: float, until_ts: float | None = None,
                  top: int = 6) -> list[dict]:
    return journal().summary_since(since_ts, until_ts, top)


def recent(limit: int = 20) -> list[dict]:
    return journal().recent(limit)


def stats() -> dict:
    return journal().stats()


def prune(now: float | None = None) -> int:
    return journal().prune(now)


# ── sampler thread ───────────────────────────────────────────────────────────

_poll_stop = threading.Event()
_poll_thread: threading.Thread | None = None
_prune_day = ""


def _poll_once() -> None:
    try:
        from core import awareness
        snap = awareness.snapshot()
    except Exception:
        snap = {"available": False}
    journal().observe(snap)
    # Once a day, on the first poll after midnight-ish, trim old spans.
    global _prune_day
    today = datetime.now().strftime("%Y-%m-%d")
    if today != _prune_day:
        _prune_day = today
        journal().prune()


def _loop(interval: float) -> None:
    while not _poll_stop.wait(interval):
        _poll_once()


def start(interval: float | None = None) -> None:
    """Start polling awareness.snapshot(). Safe to call twice. The first
    observation happens immediately so a span is open from boot."""
    global _poll_thread
    with _lock:
        if _poll_thread is not None and _poll_thread.is_alive():
            return
        _poll_stop.clear()
        _poll_thread = threading.Thread(
            target=_loop, args=(float(interval or POLL_SECONDS),),
            daemon=True, name="workspace")
    _poll_once()
    _poll_thread.start()


def stop() -> None:
    """Stop the sampler and close the current span. Safe to call twice."""
    global _poll_thread
    _poll_stop.set()
    with _lock:
        t, _poll_thread = _poll_thread, None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)
    try:
        journal().flush()
    except Exception:
        pass
