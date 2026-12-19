"""core/presence.py — is the user here, and what happened while they weren't.

WHY THIS EXISTS
    core/awareness.py knows which window is in front and how long the keyboard
    has been quiet. That is enough to answer a question, but the assistant
    still behaved as if someone were staring at it at all times: the HUD span
    at full frame rate at 3 a.m., and nothing waited to tell you what happened
    while you were getting coffee.

    Presence is a small state machine over that same idle clock. It is fed one
    observation at a time (idle seconds, is there a foreground window, is the
    assistant busy) and reports when the level changes:

        PRESENT   someone is using the machine (or has just typed)
        AMBIENT   quiet for a while: the user is probably still nearby
        AWAY      quiet long enough that the user has probably left

    The HUD dims and slows down as the level drops, and coming BACK from AWAY
    produces a digest of what the assistant did while nobody was watching:
    tasks that finished or failed, watches that fired, routines that ran. The
    digest is built from core/audit.py — the same trail the ACTIVITY panel
    reads — so there is one story, not a second log kept for the occasion.

    Busy override: while the assistant is speaking or thinking, the HUD stays
    bright (level PRESENT) even if the keyboard is quiet, because someone may
    be listening to a long answer. That is a *display* override only; the
    user's own state keeps advancing underneath so the away digest is still
    accurate when the answer ends.

WHAT IS NOT HERE
    No Qt, no timers, no threads. The desktop window polls this on its presence
    timer with values already cached by core/awareness.py; tests drive update()
    with made-up clocks and idle values.
"""
from __future__ import annotations

import time
from core import audit

PRESENT = "PRESENT"
AMBIENT = "AMBIENT"
AWAY = "AWAY"

# Quiet for this long and the HUD drops to its ambient look; quiet for this
# long and the user is treated as away. The second threshold matches
# core/awareness.IDLE_AFTER so "idle" means the same thing in both places.
AMBIENT_AFTER = 90.0
AWAY_AFTER = 300.0

MAX_DIGEST_ITEMS = 12


def _idle(value) -> float:
    try:
        return max(0.0, float(value or 0.0))
    except (TypeError, ValueError):
        return 0.0


def duration(seconds) -> str:
    """`14 minutes`, `2 hours 5 minutes` — for a sentence about being away."""
    try:
        secs = max(0.0, float(seconds or 0.0))
    except (TypeError, ValueError):
        secs = 0.0
    if secs < 60:
        return "less than a minute"
    minutes = int(secs // 60)
    if minutes < 60:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours, minutes = divmod(minutes, 60)
    out = f"{hours} hour{'s' if hours != 1 else ''}"
    if minutes:
        out += f" {minutes} minute{'s' if minutes != 1 else ''}"
    return out


def level_for(idle_seconds, *, foreground: bool = True, busy: bool = False,
              ambient_after: float = AMBIENT_AFTER,
              away_after: float = AWAY_AFTER) -> str:
    """The display level for one observation. Never raises."""
    if busy:
        return PRESENT
    idle = _idle(idle_seconds)
    if idle >= away_after:
        return AWAY
    if not foreground and idle >= ambient_after:
        return AWAY
    if idle >= ambient_after:
        return AMBIENT
    return PRESENT


class Presence:
    """Feed it observations; it returns the name of a transition, or None.

    Events:
        "ambient"  the user has gone quiet (display level AMBIENT)
        "away"     the user is away (display level AWAY once not busy)
        "present"  brief return, or the HUD brightened while busy
        "back"     a real return from AWAY; last_digest_since marks the start
                   of the period the digest should cover
    """

    def __init__(self, *, ambient_after: float = AMBIENT_AFTER,
                 away_after: float = AWAY_AFTER, clock=None):
        self.ambient_after = float(ambient_after)
        self.away_after = float(away_after)
        self._clock = clock or time.time
        now = float(self._clock())
        self.level = PRESENT          # what the HUD should show
        self.state = PRESENT          # what the user's activity alone says
        self.since = now
        self.last_away_seconds = 0.0
        self.last_digest_since = 0.0
        self.last_return_at = 0.0
        self._left_at = 0.0           # when the user was last known present
        self._was_away = False

    def update(self, idle_seconds, *, foreground: bool = True,
               busy: bool = False, now: float | None = None) -> str | None:
        now = float(self._clock() if now is None else now)
        idle = _idle(idle_seconds)
        base = level_for(idle, foreground=foreground, busy=False,
                         ambient_after=self.ambient_after,
                         away_after=self.away_after)
        shown = PRESENT if busy else base
        event: str | None = None

        if self.state != base:
            old_base = self.state
            self.state = base
            if base == PRESENT:
                if self._was_away:
                    left = self._left_at
                    self.last_away_seconds = (max(0.0, now - left)
                                              if left else 0.0)
                    self.last_digest_since = left
                    self.last_return_at = now
                    self._was_away = False
                    self._left_at = 0.0
                    event = "back"
                else:
                    self._left_at = 0.0
                    event = "present"
            else:
                if old_base == PRESENT and not self._left_at:
                    self._left_at = max(0.0, now - idle) if idle > 0 else now
                if base == AWAY:
                    self._was_away = True
                    event = "away"
                else:
                    event = "ambient"

        if shown != self.level:
            self.level = shown
            self.since = now
            if event is None:
                event = "present" if shown == PRESENT else shown.lower()
        return event


def _headline(rows: list[dict]) -> str:
    counts = {"task_done": 0, "task_failed": 0, "task_cancelled": 0,
              "task_started": 0, "watch": 0, "routine": 0, "routine_failed": 0}
    for row in rows:
        kind = row.get("kind")
        event = row.get("event")
        if kind == "task":
            if event == "done":
                counts["task_done"] += 1
            elif event == "failed":
                counts["task_failed"] += 1
            elif event == "cancelled":
                counts["task_cancelled"] += 1
            elif event == "started":
                counts["task_started"] += 1
        elif kind == "watch":
            counts["watch"] += 1
        elif kind == "routine":
            if row.get("status") == "error":
                counts["routine_failed"] += 1
            else:
                counts["routine"] += 1

    parts: list[str] = []

    def add(n: int, one: str, many: str) -> None:
        if n:
            parts.append(f"{n} {one if n == 1 else many}")

    add(counts["task_done"], "task finished", "tasks finished")
    add(counts["task_failed"], "task failed", "tasks failed")
    add(counts["task_cancelled"], "task cancelled", "tasks cancelled")
    add(counts["task_started"], "task started", "tasks started")
    add(counts["watch"], "watch fired", "watches fired")
    add(counts["routine"], "routine ran", "routines ran")
    add(counts["routine_failed"], "routine failed", "routines failed")
    if not parts:
        return ""
    if len(parts) == 1:
        return parts[0]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def _item(entry: dict, ts: float) -> dict | None:
    """One audit entry as a digest line, or None if it is not digest-worthy."""
    kind = str(entry.get("kind") or "").strip().lower()
    name = " ".join(str(entry.get("name") or "").split())[:80]
    status = str(entry.get("status") or "ok").strip().lower()
    detail = " ".join(str(entry.get("detail") or "").split())
    extra = entry.get("extra") if isinstance(entry.get("extra"), dict) else {}
    label_time = str(entry.get("time") or "")
    if not label_time:
        try:
            label_time = time.strftime("%H:%M", time.localtime(ts))
        except (OverflowError, OSError, ValueError):
            label_time = ""
    row = {"ts": ts, "time": label_time, "kind": kind, "name": name,
           "status": status, "event": "", "text": ""}

    if kind == "task":
        ev = str(extra.get("event") or "").strip().lower()
        title = name or "background task"
        if ev == "started":
            row.update(event="started", text=f"Task started — {title}")
        elif ev == "done":
            row.update(event="done", status="ok", text=f"Task finished — {title}")
        elif ev == "failed":
            why = detail[:100]
            row.update(event="failed", status="error",
                       text=f"Task failed — {title}" + (f": {why}" if why else ""))
        elif ev == "cancelled":
            row.update(event="cancelled", status="warn",
                       text=f"Task cancelled — {title}")
        else:
            return None
    elif kind == "watch":
        row.update(event="fired", text=f"Watch fired — {name or 'watch'}")
    elif kind == "routine":
        title = name or "routine"
        if status == "error":
            why = detail[:100]
            row.update(event="ran", status="error",
                       text=f"Routine failed — {title}" + (f": {why}" if why else ""))
        else:
            row.update(event="ran", text=f"Routine ran — {title}")
    else:
        return None
    row["text"] = row["text"][:220]
    return row


def digest(since, *, now: float | None = None,
           entries: list[dict] | None = None) -> dict:
    """What the audit trail recorded strictly after `since`, as a card + text.

    `entries` is only for tests; in the app it defaults to the whole in-memory
    audit ring (which holds every recorded event since launch, capped at 300).
    Never raises.
    """
    now_f = time.time() if now is None else float(now)
    try:
        since_f = float(since or 0.0)
    except (TypeError, ValueError):
        since_f = 0.0
    if entries is None:
        try:
            entries = audit.recent(audit._MAX_MEMORY)
        except Exception:
            entries = []

    rows: list[dict] = []
    for entry in entries or []:
        if not isinstance(entry, dict):
            continue
        try:
            ts = float(entry.get("ts") or 0.0)
        except (TypeError, ValueError):
            continue
        if ts <= since_f or ts > now_f + 1.0:
            continue
        item = _item(entry, ts)
        if item is not None:
            rows.append(item)

    rows.sort(key=lambda r: r["ts"])
    # A task that both started and finished while away is one line, not two.
    settled = {r["name"].strip().lower() for r in rows
               if r["kind"] == "task"
               and r["event"] in ("done", "failed", "cancelled")}
    rows = [r for r in rows
            if not (r["kind"] == "task" and r["event"] == "started"
                    and r["name"].strip().lower() in settled)]
    if len(rows) > MAX_DIGEST_ITEMS:
        rows = rows[-MAX_DIGEST_ITEMS:]

    headline = _headline(rows)
    seconds = max(0.0, now_f - since_f)
    away = duration(seconds)
    message = ""
    text = ""
    if rows:
        message = (f"You were away for {away}. "
                   f"{headline[:1].upper()}{headline[1:]}.")
        lines = [f"While you were away for {away}:", ""]
        for row in rows:
            stamp = f"{row['time']}  " if row["time"] else ""
            lines.append(f"{stamp}{row['text']}")
        text = "\n".join(lines)

    return {"since": since_f, "now": now_f, "seconds": seconds,
            "count": len(rows), "items": rows, "headline": headline,
            "message": message, "text": text}
