"""core/awareness.py — what the user is doing, from the window they are in.

WHY THIS EXISTS
    The assistant could answer "what am I working on?" by taking a screenshot
    and asking a vision model. That costs a request, takes a second, and is
    blind between asks. The operating system already knows: it has a foreground
    window and a last-input time. Reading those is one cheap API call, needs no
    pixels, and can happen every ten seconds in the background.

    This is the smallest honest perception layer: enough for "where was I?",
    "how long have I been at this?", and a NOW row on the HUD that the user can
    see and correct. It is not a screen watcher.

WHAT IS STORED, AND WHAT IS NOT
    In memory only: process name, window title, pid, and timestamps. No
    screenshots, no keystrokes, no clipboard, no browser history, nothing on
    disk. The title is held for as long as the app runs and the transition
    history is a bounded deque, so closing the app forgets all of it.

    The title can contain a document or tab name. It leaves this module only
    when the user asks a question that needs it (the `current_context` tool) or
    reads it on their own HUD; it is never put in the audit log or sent
    anywhere on its own.

IDLE
    Idle is measured from the OS's last-input time, not from the window title.
    After five quiet minutes the state becomes idle, and coming back records an
    "active" transition. That distinction is what makes "you have been in this
    window for two hours" truthful when most of it was lunch.

THREADING
    One daemon sampler thread, started by main.py. `snapshot()` and
    `summary_line()` read the cached state under a lock and never touch the
    operating system, so the Qt thread can call them on a timer. If nobody
    started the sampler (tests, a headless tool call), `snapshot()` samples once
    on demand.
"""
from __future__ import annotations

import collections
import platform
import threading
import time

_OS = platform.system()

SAMPLE_SECONDS = 10.0
IDLE_AFTER = 300.0
MAX_TRANSITIONS = 200

_lock = threading.RLock()
_stop = threading.Event()
_thread: threading.Thread | None = None

_state = {
    "available": False,      # has a foreground window ever been read?
    "foreground": False,     # is there a foreground window right now?
    "app": "",
    "title": "",
    "pid": 0,
    "since": 0.0,            # wall time the app/title last changed
    "title_since": 0.0,
    "focus_since": 0.0,      # wall time the current active stretch began
    "idle_seconds": 0.0,
    "is_idle": False,
    "sampled": 0.0,          # wall time of the last successful sample
    "error": "",
}

_transitions: collections.deque[dict] = collections.deque(maxlen=MAX_TRANSITIONS)


# ── reading the OS ───────────────────────────────────────────────────────────

def _idle_seconds() -> float | None:
    """Seconds since the last keyboard or mouse input, or None if unknown."""
    try:
        if _OS == "Windows":
            import ctypes

            class _LastInput(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint),
                            ("dwTime", ctypes.c_uint)]

            info = _LastInput()
            info.cbSize = ctypes.sizeof(info)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return None
            tick = ctypes.windll.kernel32.GetTickCount
            tick.restype = ctypes.c_uint32
            now = tick()
            # Both counters are 32-bit and wrap together; the masked
            # subtraction is correct across the wrap.
            delta = (int(now) - int(info.dwTime)) & 0xFFFFFFFF
            return delta / 1000.0
        if _OS == "Darwin":
            import Quartz
            return float(Quartz.CGEventSourceSecondsSinceLastEventType(
                Quartz.kCGEventSourceStateCombinedSessionState,
                Quartz.kCGAnyInputEventType))
    except Exception:
        return None
    return None


def _foreground() -> tuple[str, str, int]:
    """(process name, window title, pid) from screenview; never raises."""
    try:
        from core import screenview
        app, title, pid, _handle = screenview._foreground()
        return str(app or ""), str(title or ""), int(pid or 0)
    except Exception:
        return "", "", 0


def _clean(text: str, limit: int = 160) -> str:
    text = " ".join(str(text or "").split())
    return text[:limit]


def _same_app(a: str, b: str) -> bool:
    return a.strip().lower() == b.strip().lower()


def _record(kind: str, now: float, app: str, title: str,
            prev_app: str = "", prev_title: str = "",
            seconds: float = 0.0) -> None:
    _transitions.append({
        "ts": now,
        "kind": kind,
        "app": app,
        "title": title,
        "prev_app": prev_app,
        "prev_title": prev_title,
        "seconds": round(max(0.0, seconds), 1),
    })


# ── sampling ─────────────────────────────────────────────────────────────────

def _sample() -> None:
    """Read the foreground window once and fold it into the state."""
    app, title, pid = _foreground()
    idle = _idle_seconds()
    now = time.time()

    with _lock:
        prev_app = _state["app"]
        prev_title = _state["title"]
        prev_idle = _state["is_idle"]
        had_window = _state["available"]

        # A locked screen or a desktop with no focused window reports nothing.
        # Keep the last known window rather than replacing it with blanks; the
        # idle clock already tells the truth about whether anyone is there.
        has_window = bool(app or title)
        new_app = _clean(app, 80) if has_window else prev_app
        new_title = _clean(title) if has_window else prev_title
        if has_window:
            _state["app"] = new_app
            _state["title"] = new_title
            _state["pid"] = pid
            _state["foreground"] = True
            _state["available"] = True
            _state["error"] = ""
        else:
            _state["foreground"] = False
            if not had_window:
                _state["error"] = "no foreground window"

        if idle is not None:
            _state["idle_seconds"] = float(idle)
            _state["is_idle"] = idle >= IDLE_AFTER
        _state["sampled"] = now

        if has_window and not had_window:
            # The first window this run has ever seen. There is no previous
            # window to compare against, so this is a start, not a switch.
            _state["since"] = _state["title_since"] = now
            _state["focus_since"] = now - (_state["idle_seconds"]
                                           if _state["is_idle"] else 0.0)
            _record("start", now, new_app, new_title)
        elif has_window:
            if not _same_app(new_app, prev_app):
                _record("app", now, new_app, new_title,
                        prev_app, prev_title, now - _state["since"])
                _state["since"] = _state["title_since"] = now
            elif new_title and new_title != prev_title:
                _record("title", now, new_app, new_title,
                        prev_app, prev_title, now - _state["title_since"])
                _state["title_since"] = now

        # Idle transitions are recorded once per crossing, not once per sample.
        if _state["is_idle"] and not prev_idle:
            _record("idle", now, new_app, new_title, seconds=0.0)
        elif not _state["is_idle"] and prev_idle:
            _state["focus_since"] = now - _state["idle_seconds"]
            _record("active", now, new_app, new_title, seconds=0.0)


def _loop() -> None:
    while not _stop.wait(SAMPLE_SECONDS):
        try:
            _sample()
        except Exception as e:                     # a perception layer must
            with _lock:                            # never take the app down
                _state["error"] = f"{type(e).__name__}: {e}"


def start() -> None:
    """Begin sampling in the background, once. Safe to call twice."""
    global _thread
    with _lock:
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, daemon=True,
                                   name="awareness")
    _sample()                                      # answer the first question
    _thread.start()


def stop() -> None:
    """Stop the sampler. Safe to call twice."""
    global _thread
    _stop.set()
    with _lock:
        t, _thread = _thread, None
    if t is not None and t.is_alive():
        t.join(timeout=2.0)


# ── reading the cached state ─────────────────────────────────────────────────

def _copy_state() -> dict:
    with _lock:
        out = dict(_state)
    return out


def snapshot(include_recent: bool = False, recent_limit: int = 6) -> dict:
    """A copy of the current state. Cheap; reads the cache, not the OS.

    If the sampler was never started, this samples once so a tool call still
    works in a test harness or a plugin host.
    """
    with _lock:
        need_sample = _state["sampled"] <= 0
    if need_sample:
        try:
            _sample()
        except Exception:
            pass
    out = _copy_state()
    out["active_for"] = (max(0.0, time.time() - out["focus_since"])
                         if out["focus_since"] else 0.0)
    out["in_app_for"] = (max(0.0, time.time() - out["since"])
                         if out["since"] else 0.0)
    out["in_title_for"] = (max(0.0, time.time() - out["title_since"])
                           if out["title_since"] else 0.0)
    if include_recent:
        try:
            limit = max(0, min(20, int(recent_limit or 6)))
        except (TypeError, ValueError):
            limit = 6
        with _lock:
            rows = list(_transitions)[-limit:] if limit else []
        out["recent"] = [dict(r) for r in rows]
    else:
        out["recent"] = []
    return out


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


_APP_NAMES = {
    "code.exe": "Visual Studio Code",
    "code": "Visual Studio Code",
    "chrome.exe": "Chrome",
    "msedge.exe": "Edge",
    "firefox.exe": "Firefox",
    "explorer.exe": "File Explorer",
    "winword.exe": "Word",
    "excel.exe": "Excel",
    "powerpnt.exe": "PowerPoint",
    "notepad.exe": "Notepad",
    "notepad++.exe": "Notepad++",
    "spotify.exe": "Spotify",
    "discord.exe": "Discord",
    "slack.exe": "Slack",
    "teams.exe": "Teams",
    "ms-teams.exe": "Teams",
    "zoom.exe": "Zoom",
    "steam.exe": "Steam",
    "obs64.exe": "OBS",
    "photoshop.exe": "Photoshop",
    "cmd.exe": "Command Prompt",
    "powershell.exe": "PowerShell",
    "windowsterminal.exe": "Windows Terminal",
    "python.exe": "Python",
    "pythonw.exe": "Python",
}

_SHORT_NAMES = {
    "visual studio code": "CODE",
    "file explorer": "FILES",
    "command prompt": "TERMINAL",
    "windows terminal": "TERMINAL",
    "powerpoint": "SLIDES",
}


def _app_name(app: str) -> str:
    raw = str(app or "").strip()
    key = raw.lower()
    if key in _APP_NAMES:
        return _APP_NAMES[key]
    if key.endswith(".exe"):
        raw = raw[:-4]
    return raw or "the desktop"


def _app_label(app: str) -> str:
    """The HUD's short form: CODE, CHROME, FILES — at most nine characters."""
    name = _app_name(app)
    short = _SHORT_NAMES.get(name.lower(), name)
    short = short.upper().replace(".EXE", "")
    return short[:9] or "DESKTOP"


def describe(include_recent: bool = False, recent_limit: int = 4) -> str:
    """One or two sentences the assistant can say aloud. Never raises."""
    try:
        s = snapshot(include_recent=include_recent, recent_limit=recent_limit)
        if not s["available"]:
            return ("I cannot read the foreground window on this system, so I "
                    "do not know what you are doing right now.")

        if s["is_idle"]:
            line = (f"The computer has been idle for "
                    f"{_duration(s['idle_seconds'])}.")
            if s["app"]:
                line += f" The last window in front was {_app_name(s['app'])}"
                if s["title"]:
                    line += f" — {s['title']}"
                line += "."
        elif s["foreground"]:
            line = f"You are in {_app_name(s['app'])}"
            if s["title"]:
                line += f" — {s['title']}"
            line += (f", and have been for {_duration(s['active_for'])}"
                     f" ({_duration(s['in_app_for'])} in this app).")
        else:
            line = "No window has focus right now."
            if s["app"]:
                line += f" The last window was {_app_name(s['app'])}"
                if s["title"]:
                    line += f" — {s['title']}"
                line += "."
            if s["idle_seconds"]:
                line += f" No input for {_duration(s['idle_seconds'])}."

        if include_recent:
            apps = []
            for row in reversed(s.get("recent") or []):
                if row.get("kind") != "app":
                    continue
                prev = row.get("prev_app") or ""
                if prev and (not apps or not _same_app(prev, apps[-1][0])):
                    apps.append((prev, float(row.get("seconds") or 0.0)))
                if len(apps) >= max(1, min(6, int(recent_limit or 4))):
                    break
            if apps:
                parts = [f"{_app_name(a)} ({_duration(sec)})" for a, sec in apps]
                line += " Before that: " + ", then ".join(parts) + "."
        return line
    except Exception as e:
        return f"I could not read what is in front of you just now: {e}"


def summary_line() -> str:
    """The HUD's one-liner, e.g. `CODE · 12m` or `IDLE · 8m`.

    Reads only the cache, so it is safe to call from a paint/timer path. Empty
    until the first sample, which is honest: the HUD says `--` rather than
    inventing a window.
    """
    with _lock:
        s = dict(_state)
    if s["sampled"] <= 0:
        return ""
    if s["is_idle"]:
        return f"IDLE · {_short_duration(s['idle_seconds'])}"
    if not s["app"]:
        return ""
    since = s["since"] or s["sampled"]
    return f"{_app_label(s['app'])} · {_short_duration(time.time() - since)}"


def _short_duration(seconds: float) -> str:
    seconds = max(0.0, float(seconds or 0.0))
    if seconds < 60:
        return "<1m"
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h" if not minutes else f"{hours}h{minutes:02d}"


def recent(limit: int = 10) -> list[dict]:
    """The last transitions, oldest first, for a digest or a test."""
    limit = max(0, min(MAX_TRANSITIONS, int(limit or 10)))
    with _lock:
        rows = list(_transitions)[-limit:] if limit else []
    return [dict(r) for r in rows]
