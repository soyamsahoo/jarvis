"""core/vision.py — continuous screen perception, kept in memory only.

WHY THIS EXISTS
    `core/awareness.py` samples WHICH WINDOW is in front every ten seconds, and
    `screenview.look()` reads a full control tree on demand. Neither answers
    "did the screen just change, and what is on it right now?" without a fresh
    tree walk or a screenshot. This module is the missing middle layer: a small
    background sampler that records, every couple of seconds, the foreground
    window, a coarse picture fingerprint and the cursor position, and keeps a
    bounded history of changes.

    It is the continuous half of vision. On-demand, exact perception stays in
    `screenview.look()` (accessibility tree, OCR fallback) and the `screen_look`
    / `screen_read` tools; this file only answers, cheaply and truthfully:
      * what is on screen now (app, title, cursor),
      * when it last changed,
      * what changed recently (app switch, title change, picture change).

WHAT IS STORED, AND WHAT IS NOT
    In memory only. App name, window title, a 12-byte picture digest, cursor
    x/y and timestamps. No screenshots, no pixels, no keystrokes, no clipboard,
    nothing on disk. Closing the app forgets all of it.

PRIVACY
    Before a title is stored or a single pixel is grabbed, the foreground app
    and title are checked with `core.privacy.is_private()`. When a blacklisted
    window is in front (bank, password manager, private browsing) the sample is
    skipped: nothing captured, no title kept, and the state says `private=True`
    so callers refuse instead of showing stale data. This check is not optional
    and cannot be turned off by a parameter.

IDLE AND THREADING
    One daemon thread, started by main.py next to `awareness.start()`. The
    public functions read cached state under a lock and never touch the OS,
    except `sample_once()` (which the sampler calls) and `cursor()` (a live
    pointer read). Every function is wrapped so a perception failure is a fact
    in `state["error"]`, never an exception.
"""
from __future__ import annotations

import collections
import threading
import time

DEFAULT_INTERVAL = 2.5
MIN_INTERVAL = 0.5
MAX_INTERVAL = 30.0
MAX_EVENTS = 300

_lock = threading.RLock()
_stop = threading.Event()
_changed_event = threading.Event()
_thread: threading.Thread | None = None
_interval = DEFAULT_INTERVAL

_state = {
    "available": False,      # has a screen sample ever succeeded?
    "app": "",
    "title": "",
    "pid": 0,
    "digest": "",            # coarse picture fingerprint of the last safe sample
    "app_since": 0.0,        # wall time the app/title last changed
    "changed": 0.0,          # wall time anything (app, title, picture) last changed
    "cursor": {"x": 0, "y": 0, "ok": False, "at": 0.0},
    "screen": {"left": 0, "top": 0, "width": 0, "height": 0},
    "samples": 0,
    "private": False,        # the foreground window is blacklisted
    "sampled": 0.0,          # wall time of the last successful sample
    "error": "",
}

_history: collections.deque[dict] = collections.deque(maxlen=MAX_EVENTS)


# ── OS seams (patched by tests) ──────────────────────────────────────────────

def _read_foreground() -> tuple[str, str, int]:
    """(process name, window title, pid). Never raises."""
    try:
        from core import screenview
        app, title, pid, _handle = screenview._foreground()
        return str(app or ""), str(title or ""), int(pid or 0)
    except Exception:
        return "", "", 0


def _read_pixels() -> str:
    """A coarse fingerprint of the picture. Empty when capture is unavailable."""
    try:
        from core import screenview
        return str(screenview._digest_pixels() or "")
    except Exception:
        return ""


def _read_cursor() -> tuple[int, int] | None:
    """Live pointer position, or None when it cannot be read."""
    try:
        from core import cursor
        return cursor.user_position()
    except Exception:
        return None


def _read_bounds() -> tuple[int, int, int, int]:
    """Logical screen bounds (left, top, width, height)."""
    try:
        from core import screenview
        return tuple(screenview._logical_screen())
    except Exception:
        return (0, 0, 0, 0)


def _is_private(app: str, title: str) -> bool:
    """Is this window blacklisted? Fails closed: True when unsure."""
    try:
        from core import privacy
        return bool(privacy.is_private(app, title))
    except Exception:
        return True


def _clean(text: str, limit: int = 160) -> str:
    return " ".join(str(text or "").split())[:limit]


def _key(app: str, title: str, digest: str, private: bool) -> tuple:
    return (str(app or "").strip().lower(), str(title or "").strip(),
            str(digest or ""), bool(private))


# ── Sampling ─────────────────────────────────────────────────────────────────

def _record(kind: str, now: float, app: str, title: str,
            prev_app: str = "", prev_title: str = "",
            seconds: float = 0.0, pixels_changed: bool = False) -> None:
    _history.append({
        "ts": now,
        "kind": kind,
        "app": app,
        "title": title,
        "prev_app": prev_app,
        "prev_title": prev_title,
        "seconds": round(max(0.0, seconds), 1),
        "pixels_changed": bool(pixels_changed),
    })


def sample_once() -> dict:
    """Take one screen sample and fold it into the rolling state. Never raises."""
    try:
        app, title, pid = _read_foreground()
    except Exception as e:
        with _lock:
            _state["error"] = f"{type(e).__name__}: {e}"
        return snapshot()

    now = time.time()
    app = _clean(app, 80)
    title = _clean(title)

    try:
        private = _is_private(app, title) if (app or title) else False
    except Exception:
        private = True

    if private:
        with _lock:
            prev_app, prev_title = _state["app"], _state["title"]
            was_private = bool(_state["private"])
            _state["private"] = True
            _state["app"] = ""
            _state["title"] = ""
            _state["pid"] = 0
            _state["digest"] = ""
            _state["sampled"] = now
            _state["samples"] += 1
            _state["error"] = ""
            _state["available"] = True
            if not was_private:
                _state["changed"] = now
                _state["app_since"] = now
                _record("private", now, "", "", prev_app, prev_title,
                        now - (_state["app_since"] or now))
                _changed_event.set()
        return snapshot()

    try:
        digest = _read_pixels()
    except Exception:
        digest = ""

    try:
        pos = _read_cursor()
    except Exception:
        pos = None

    try:
        bounds = _read_bounds()
    except Exception:
        bounds = (0, 0, 0, 0)

    with _lock:
        prev_app, prev_title, prev_digest = (
            _state["app"], _state["title"], _state["digest"])
        was_private = bool(_state["private"])
        same_app = (prev_app.strip().lower() == app.strip().lower())
        same_title = (prev_title.strip() == title.strip())
        pixels_changed = bool(
            digest and prev_digest and digest != prev_digest
            and not was_private)

        changed = (was_private or not same_app or not same_title
                   or pixels_changed)

        if changed:
            if was_private or not same_app:
                kind = "app"
            elif not same_title:
                kind = "title"
            else:
                kind = "visual"
            spent = now - (_state["app_since"] or now)
            _record(kind, now, app, title, prev_app, prev_title, spent,
                    pixels_changed)
            _state["changed"] = now
            if was_private or not same_app or not same_title:
                _state["app_since"] = now
            _changed_event.set()

        if not _state["app_since"]:
            _state["app_since"] = now
        if not _state["changed"]:
            _state["changed"] = now

        _state["private"] = False
        _state["app"] = app
        _state["title"] = title
        _state["pid"] = pid
        _state["digest"] = digest
        _state["screen"] = {
            "left": int(bounds[0]), "top": int(bounds[1]),
            "width": int(bounds[2]), "height": int(bounds[3]),
        }
        _state["cursor"] = {
            "x": int(pos[0]) if pos else _state["cursor"]["x"],
            "y": int(pos[1]) if pos else _state["cursor"]["y"],
            "ok": bool(pos),
            "at": now,
        }
        _state["samples"] += 1
        _state["sampled"] = now
        _state["available"] = True
        _state["error"] = ""
    return snapshot()


def _loop() -> None:
    while not _stop.wait(_interval):
        try:
            sample_once()
        except Exception as e:                    # a perception layer must
            with _lock:                            # never take the app down
                _state["error"] = f"{type(e).__name__}: {e}"


def start(interval: float | None = None) -> bool:
    """Begin sampling in the background, once. Returns whether it is running."""
    global _thread, _interval
    if interval is not None:
        try:
            _interval = max(MIN_INTERVAL, min(MAX_INTERVAL,
                                              float(interval)))
        except (TypeError, ValueError):
            pass
    with _lock:
        if _thread is not None and _thread.is_alive():
            return True
        _stop.clear()
        _thread = threading.Thread(target=_loop, daemon=True,
                                   name="screen-vision")
    try:
        sample_once()
    except Exception:
        pass
    _thread.start()
    return True


def stop() -> None:
    """Stop the sampler. Safe to call twice."""
    global _thread
    _stop.set()
    with _lock:
        t, _thread = _thread, None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)


def running() -> bool:
    with _lock:
        return bool(_thread is not None and _thread.is_alive())


def interval() -> float:
    with _lock:
        return float(_interval)


# ── Reading cached state ─────────────────────────────────────────────────────

def snapshot(include_recent: bool = False, recent_limit: int = 6) -> dict:
    """A copy of the current state. Cheap; reads the cache, not the OS."""
    with _lock:
        need_sample = _state["sampled"] <= 0
    if need_sample:
        try:
            sample_once()
        except Exception:
            pass
    now = time.time()
    with _lock:
        out = dict(_state)
        out["cursor"] = dict(_state["cursor"])
        out["screen"] = dict(_state["screen"])
        if include_recent:
            try:
                limit = max(0, min(50, int(recent_limit or 6)))
            except (TypeError, ValueError):
                limit = 6
            rows = list(_history)[-limit:] if limit else []
        else:
            rows = []
        out["samples"] = int(out.get("samples") or 0)
    out["in_app_for"] = (max(0.0, now - float(out["app_since"]))
                         if out.get("app_since") else 0.0)
    out["unchanged_for"] = (max(0.0, now - float(out["changed"]))
                            if out.get("changed") else 0.0)
    out["recent"] = [dict(r) for r in rows]
    return out


def history(limit: int = 10) -> list[dict]:
    """Recent screen change events, oldest first."""
    try:
        n = max(0, min(MAX_EVENTS, int(10 if limit is None else limit)))
    except (TypeError, ValueError):
        n = 10
    with _lock:
        rows = list(_history)[-n:] if n else []
    return [dict(r) for r in rows]


def cursor() -> dict:
    """Read the pointer position live. Never raises."""
    pos = _read_cursor()
    if pos is None:
        return {"ok": False, "x": 0, "y": 0, "error": "the pointer position "
                "could not be read on this system"}
    return {"ok": True, "x": int(pos[0]), "y": int(pos[1]), "error": ""}


def wait_change(timeout_s: float = 5.0, poll_s: float = 0.2) -> dict:
    """Wait until app, title or picture changes. Never raises.

    Uses the background sampler's change event when it is running, and falls
    back to sampling here when it is not (tests, a headless call).
    """
    try:
        timeout = max(0.0, min(30.0, float(timeout_s)))
    except (TypeError, ValueError):
        timeout = 5.0
    try:
        poll = max(0.02, min(2.0, float(poll_s)))
    except (TypeError, ValueError):
        poll = 0.2
    started = time.monotonic()
    deadline = started + timeout
    before = snapshot()
    key = _key(before.get("app"), before.get("title"),
               before.get("digest"), before.get("private"))
    _changed_event.clear()

    while time.monotonic() < deadline:
        remaining = max(0.01, deadline - time.monotonic())
        if running():
            _changed_event.wait(min(poll, remaining))
            _changed_event.clear()
        else:
            time.sleep(min(poll, remaining))
        if not running():
            try:
                sample_once()
            except Exception:
                pass
        current = snapshot()
        now_key = _key(current.get("app"), current.get("title"),
                       current.get("digest"), current.get("private"))
        if now_key != key:
            return {
                "changed": True,
                "waited_s": round(time.monotonic() - started, 2),
                "observation": current,
            }

    final = snapshot()
    final_key = _key(final.get("app"), final.get("title"),
                     final.get("digest"), final.get("private"))
    return {
        "changed": final_key != key,
        "waited_s": round(time.monotonic() - started, 2),
        "observation": final,
    }


def forget() -> None:
    """Drop all sampled state and history. For tests and a closed session."""
    with _lock:
        _history.clear()
        _state.update({
            "available": False, "app": "", "title": "", "pid": 0,
            "digest": "", "app_since": 0.0, "changed": 0.0,
            "cursor": {"x": 0, "y": 0, "ok": False, "at": 0.0},
            "screen": {"left": 0, "top": 0, "width": 0, "height": 0},
            "samples": 0, "private": False, "sampled": 0.0, "error": "",
        })
    _changed_event.clear()


def _duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0.0))
    if seconds < 60:
        return "under a minute"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, minutes = divmod(minutes, 60)
    text = f"{hours} hour{'s' if hours != 1 else ''}"
    if minutes:
        text += f" {minutes} minute{'s' if minutes != 1 else ''}"
    return text


def describe(include_recent: bool = False) -> str:
    """One or two sentences the assistant can say aloud. Never raises."""
    try:
        s = snapshot(include_recent=include_recent)
        if s.get("private"):
            return ("A private window is in front, so I am not looking at the "
                    "screen right now.")
        if not s.get("available") or not (s.get("app") or s.get("title")):
            return "I have not read the screen yet."
        app = s.get("app") or "the desktop"
        line = f"The screen shows {app}"
        if s.get("title"):
            line += f" — {s['title']}"
        line += f", unchanged for {_duration(s.get('unchanged_for', 0.0))}."
        line += (f" It has been in this window for "
                 f"{_duration(s.get('in_app_for', 0.0))}.")
        if include_recent:
            rows = s.get("recent") or []
            kinds = [r.get("kind") for r in rows if r.get("kind")]
            if kinds:
                line += " Recent changes: " + ", ".join(kinds[-5:]) + "."
        return line
    except Exception as e:
        return f"I could not read the screen sampling state just now: {e}"
