"""core/audit.py - a small, durable record of what the assistant did.

WHY THIS EXISTS
    Before this file, the only trace of a tool call was a line printed to a
    console that may not even be attached (the desktop shortcut runs pythonw),
    plus a phrase in the conversation log that the user can scroll past. There
    was no way to answer "what did it do at 14:32?", "how long did that take?",
    or "which arguments did it send?" - and no way for the HUD to show any of it.

    This module keeps two views of the same fact:

      - an in-memory ring buffer (newest 300) for the ACTIVITY panel, which is
        read every few seconds and must never touch disk;
      - one JSON line per event under reports/audit/YYYY-MM-DD.jsonl, which
        survives a crash and can be read by a person or a future analysis job.

    It is deliberately not the policy engine, the logger, or the tracer. It is
    the one thing all three will eventually read: a record of what happened.

WHAT IS REDACTED
    Arguments are summarised, not copied. Keys whose names look like secrets
    (key, token, password, secret, authorization, cookie) are replaced with
    "***", strings are cut to 300 characters, and only the first 20 items of a
    list are kept. A future audit UI can therefore show the shape of a call
    without turning the log into a second copy of the user's credentials.

THREADING
    record() is called from the asyncio loop, from executor threads, and from
    the watch engine. It takes a lock around the deque and the file append; the
    work is a few hundred bytes, so callers do not notice it. Nothing here
    imports Qt.
"""
from __future__ import annotations

import json
import os
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

_BASE_DIR = Path(__file__).resolve().parent.parent
_AUDIT_DIR = _BASE_DIR / "reports" / "audit"
_MAX_MEMORY = 300

_entries: deque[dict] = deque(maxlen=_MAX_MEMORY)
_lock = threading.RLock()

_SECRET_WORDS = ("key", "token", "secret", "password", "passwd", "authorization",
                 "auth", "cookie", "credential")


def _redact(value: Any, depth: int = 0) -> Any:
    """A JSON-safe copy with secret-looking fields masked and long text cut."""
    if depth > 4:
        return "..."
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            name = str(k)
            if any(word in name.lower() for word in _SECRET_WORDS):
                out[name] = "***"
            else:
                out[name] = _redact(v, depth + 1)
        return out
    if isinstance(value, (list, tuple)):
        return [_redact(v, depth + 1) for v in list(value)[:20]]
    if isinstance(value, str):
        return value if len(value) <= 300 else value[:297] + "..."
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)[:300]


def _write_line(entry: dict) -> None:
    """Append one JSON line, one file per day. Failure never breaks a tool."""
    try:
        _AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        path = _AUDIT_DIR / f"{datetime.now():%Y-%m-%d}.jsonl"
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        with _lock:
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception as e:
        # A tool must never fail because the audit file could not be written.
        # One short line, not a traceback, so a read-only disk does not spam.
        print(f"[Audit] write skipped: {e}")


def record(kind: str, name: str = "", detail: str = "", status: str = "ok",
           duration_ms: float = 0, extra: dict | None = None) -> dict:
    """Record one event and return the entry (for immediate display/tests)."""
    entry = {
        "ts": time.time(),
        "time": datetime.now().strftime("%H:%M:%S"),
        "kind": str(kind or "event")[:32],
        "name": str(name or "")[:80],
        "detail": str(detail or "")[:300],
        "status": str(status or "ok")[:16],
        "duration_ms": int(max(0, duration_ms or 0)),
    }
    if extra:
        entry["extra"] = _redact(extra)
    with _lock:
        _entries.append(entry)
    _write_line(entry)
    return entry


def tool(name: str, args: dict | None, result: Any, duration_ms: float,
         ok: bool = True) -> dict:
    """Convenience wrapper for one tool call. `result` is shortened, never
    stored whole: the conversation already has the full text."""
    text = str(result if result is not None else "")
    if len(text) > 300:
        text = text[:297] + "..."
    return record(
        "tool",
        name=name,
        detail=text,
        status="ok" if ok else "error",
        duration_ms=duration_ms,
        extra={"args": args or {}},
    )


def recent(limit: int = 12) -> list[dict]:
    """Newest first, copies so a caller cannot mutate the buffer."""
    with _lock:
        items = list(_entries)[-max(1, int(limit)):]
    return [dict(item) for item in reversed(items)]


def clear() -> None:
    """Forget the in-memory list. The JSONL files stay on disk on purpose."""
    with _lock:
        _entries.clear()


def stats() -> dict:
    """A tiny summary for a health panel or a test."""
    with _lock:
        total = len(_entries)
        errors = sum(1 for e in _entries if e.get("status") == "error")
    return {"buffered": total, "errors": errors,
            "dir": str(_AUDIT_DIR)}
