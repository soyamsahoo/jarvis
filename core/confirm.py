"""
core/confirm.py — a confirmation the model cannot forge.

THE PROBLEM WITH THE OLD GATE
    computer_settings guarded shutdown and restart like this:

        confirmed = str(params.get("confirmed", "")).lower()
        if confirmed not in ("yes", "true", "1", "confirm"):
            return "Please confirm by calling again with confirmed=yes."

    `confirmed` is a tool parameter, which means the *model* writes it. Nothing
    stops it from sending confirmed=yes on the first call, and nothing checks
    that a human was ever involved. It was a convention, not a gate — and its
    coverage was two actions, so deleting files and switching off the WiFi the
    assistant is talking over went through with no gate at all.

THE DESIGN HERE
    The confirmation token is issued by the *interface*, never by the model:

      1. An action calls `request(...)` with a callable that does the real work.
      2. This module hands the UI a banner with CONFIRM / CANCEL, notifies any
         listeners (phone dashboard, Telegram) with the same request, and
         returns IMMEDIATELY with a sentence for the model to say out loud.
      3. If — and only if — a human answers CONFIRM (desktop), approves on the
         phone dashboard, or taps Approve in Telegram, the interface calls
         `resolve(...)`, which runs the stored callable off the Qt thread.

    Nothing blocks. The model keeps talking while the banner is up, so this
    costs no latency at all; in fact it is cheaper than the old gate, which
    burned two tool round trips (reject, then re-call) on every shutdown.

ONE SLOT, ONE APPROVAL
    There is one live request at a time, with its own id and a ten-minute
    expiry. Every transition is recorded in the audit log (`core/audit.py`):
    pending, approved, denied, expired, and who answered (desktop, phone,
    telegram). A timer expires the request even if nobody touches anything, so
    a forgotten banner cannot stay live for the rest of the day.

WHAT BELONGS HERE AND WHAT DOES NOT
    Only genuinely irreversible things, or actions that leave the machine under
    the user's identity. Anything that can be reversed should be done at once
    and pushed onto core/undo.py instead — undo is faster than a question, and
    an assistant that asks before every action is one nobody uses.
"""

from __future__ import annotations

import secrets
import threading
import time
from dataclasses import dataclass
from typing import Callable, Optional

from core import audit

# An approval waits up to ten minutes: long enough to pick up the phone or walk
# back to the desk, short enough that a forgotten request does not stay live
# for a whole session.
TIMEOUT_SECONDS = 600.0


@dataclass
class _Pending:
    id:           str
    key:          str
    title:        str
    detail:       str
    run:          Callable[[], str]
    at:           float     # time.monotonic() when requested
    expires_at:   float     # time.monotonic() deadline
    created_wall: float     # time.time() shown to clients
    expires_wall: float     # time.time() deadline for clients


_pending: Optional[_Pending] = None
_lock = threading.RLock()
_timer: Optional[threading.Timer] = None

# Set once at startup by main.py. Signature: (title, detail) -> None for show,
# and () -> None for hide. Both are marshalled onto the Qt thread by the UI.
_show_cb: Optional[Callable[[str, str], None]] = None
_hide_cb: Optional[Callable[[], None]] = None
_log_cb:  Optional[Callable[[str], None]] = None
# Optional observer for phone / Telegram transports. Called with plain event
# dicts, outside the lock: {"event": "request", ...} or
# {"event": "resolved", "id", "key", "title", "accepted", "source"}.
_listener: Optional[Callable[[dict], None]] = None


def bind(show, hide, log=None) -> None:
    """Wire this module to the HUD. Called once from main.py at startup."""
    global _show_cb, _hide_cb, _log_cb
    _show_cb, _hide_cb, _log_cb = show, hide, log


def set_listener(fn: Optional[Callable[[dict], None]]) -> None:
    """Register (or clear) the notification sink for remote approvals."""
    global _listener
    _listener = fn


def _log(msg: str) -> None:
    if _log_cb:
        try:
            _log_cb(msg)
        except Exception:
            pass


def _notify(event: dict) -> None:
    fn = _listener
    if fn is None:
        return
    try:
        fn(dict(event))
    except Exception as e:
        print(f"[Confirm] listener failed: {e}")


def _audit(status: str, p: _Pending, source: str = "") -> None:
    """Record one approval transition. Never lets an audit failure break a gate."""
    try:
        extra = {"approval_id": p.id, "action": p.key}
        if source:
            extra["source"] = source
        audit.record("approval", name=p.title, detail=p.detail,
                     status=status, extra=extra)
    except Exception:
        pass


# ── Timer / expiry ──────────────────────────────────────────────────────────

def _cancel_timer_locked() -> None:
    global _timer
    t, _timer = _timer, None
    if t is not None:
        try:
            t.cancel()
        except Exception:
            pass


def _start_timer_locked(pid: str, seconds: float) -> None:
    global _timer
    t = threading.Timer(max(0.0, float(seconds)), _expire_id, args=(pid,))
    t.daemon = True
    _timer = t
    t.start()


def _after_expired(p: _Pending) -> None:
    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass
    _log(f"SYS: Confirmation expired — {p.title}")
    _audit("expired", p, source="timeout")
    _notify({"event": "resolved", "id": p.id, "key": p.key,
             "title": p.title, "accepted": False, "source": "expired"})


def _expire_id(pid: str) -> None:
    """Timer callback: expire the pending request if it is still this one."""
    global _pending
    p: Optional[_Pending] = None
    with _lock:
        cur = _pending
        if cur is None or cur.id != pid:
            return
        remaining = cur.expires_at - time.monotonic()
        if remaining > 0:
            # Woke a touch early — wait out the rest rather than expiring late.
            _start_timer_locked(pid, remaining)
            return
        p, _pending = cur, None
        _timer = None
    _after_expired(p)


def _sweep_expired() -> None:
    """Expire a stale request immediately (timer may not have run yet)."""
    global _pending
    p: Optional[_Pending] = None
    with _lock:
        cur = _pending
        if cur is not None and time.monotonic() >= cur.expires_at:
            p, _pending = cur, None
            _cancel_timer_locked()
    if p is not None:
        _after_expired(p)


# ── Public API ──────────────────────────────────────────────────────────────

def request(key: str, title: str, detail: str, run: Callable[[], str]) -> str:
    """Park an irreversible action behind the approval gate.

    Returns the sentence the tool should hand back to the model — phrased as an
    instruction so the assistant asks the user out loud in their own language,
    rather than reading an English string verbatim."""
    global _pending

    if _show_cb is None:
        # No interface bound (headless, or a very early call). Refuse rather
        # than silently performing something irreversible.
        return (f"I cannot confirm '{title}' right now because the interface is "
                f"not available, so I have not done it.")

    _sweep_expired()

    now = time.monotonic()
    ttl = float(TIMEOUT_SECONDS)
    pid = secrets.token_urlsafe(8)
    p = _Pending(
        id=pid,
        key=str(key),
        title=str(title),
        detail=str(detail),
        run=run,
        at=now,
        expires_at=now + ttl,
        created_wall=time.time(),
        expires_wall=time.time() + ttl,
    )

    old: Optional[_Pending] = None
    with _lock:
        if _pending is not None:
            old = _pending
            _cancel_timer_locked()
        _pending = p
        _start_timer_locked(pid, ttl)

    if old is not None:
        _audit("expired", old, source="replaced")
        _notify({"event": "resolved", "id": old.id, "key": old.key,
                 "title": old.title, "accepted": False, "source": "replaced"})

    try:
        _show_cb(p.title, p.detail)
    except Exception as e:
        with _lock:
            if _pending is p:
                _pending = None
            _cancel_timer_locked()
        return f"Could not ask for confirmation: {e}. Nothing was done."

    _log(f"SYS: Awaiting confirmation — {p.title}")
    _audit("pending", p)
    _notify({"event": "request", "id": p.id, "key": p.key,
             "title": p.title, "detail": p.detail,
             "created_at": p.created_wall, "expires_at": p.expires_wall,
             "timeout": ttl})
    return (
        f"[CONFIRMATION_PENDING] I have put a confirmation on screen for: {p.title}. "
        f"Say ONE short sentence in the user's own language telling them you need "
        f"them to confirm it on the HUD before you do it. Do not claim it is done."
    )


def resolve(accepted: bool, approval_id: Optional[str] = None,
            source: str = "desktop") -> str:
    """Answer the pending request. Returns 'approved', 'denied', 'expired', or
    'missing'.

    Called by the desktop UI, the phone dashboard endpoint and Telegram — from
    the Qt thread, the event loop or a worker thread. The accepted callable
    runs on its own worker thread so a shutdown never freezes the interface."""
    global _pending
    p: Optional[_Pending] = None
    expired: Optional[_Pending] = None

    with _lock:
        cur = _pending
        if cur is None:
            return "missing"
        if approval_id is not None and str(approval_id) != cur.id:
            return "missing"
        if time.monotonic() >= cur.expires_at:
            expired, _pending = cur, None
            _cancel_timer_locked()
        else:
            p, _pending = cur, None
            _cancel_timer_locked()

    if expired is not None:
        _after_expired(expired)
        return "expired"

    assert p is not None
    if _hide_cb:
        try:
            _hide_cb()
        except Exception:
            pass

    if not accepted:
        _log(f"SYS: Cancelled — {p.title}")
        _audit("denied", p, source=source)
        _notify({"event": "resolved", "id": p.id, "key": p.key,
                 "title": p.title, "accepted": False, "source": source})
        return "denied"

    _audit("approved", p, source=source)
    _notify({"event": "resolved", "id": p.id, "key": p.key,
             "title": p.title, "accepted": True, "source": source})

    def _worker():
        try:
            result = p.run() or "Done."
            _log(f"SYS: Confirmed — {p.title}. {result}")
        except Exception as e:
            _log(f"ERR: {p.title} failed — {e}")

    threading.Thread(target=_worker, daemon=True,
                     name=f"confirm-{p.key}").start()
    return "approved"


def pending_title() -> str:
    """'' when nothing is waiting. Lets an action avoid stacking two banners."""
    _sweep_expired()
    with _lock:
        if _pending is None:
            return ""
        return _pending.title


def pending() -> list[dict]:
    """The live request(s) for the phone dashboard, newest state as of now."""
    _sweep_expired()
    now = time.monotonic()
    with _lock:
        cur = _pending
        if cur is None:
            return []
        remaining = max(0.0, cur.expires_at - now)
        return [{
            "id":         cur.id,
            "key":        cur.key,
            "title":      cur.title,
            "detail":     cur.detail,
            "created_at": cur.created_wall,
            "expires_at": cur.expires_wall,
            "expires_in": round(remaining, 1),
        }]
