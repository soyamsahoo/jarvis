"""core/cursor.py — how the pointer travels, and how a person can see where it is going.

WHY THIS EXISTS
    The old pointer code did `pyautogui.moveTo(x, y, duration=0.3)`: a straight
    line at constant speed that starts and stops dead. It works, but it looks
    like a machine slamming a cursor into a wall, and if the user happens to be
    on the mouse at that moment the two fight over it until the click lands
    somewhere neither of them chose.

    This module is the travel layer under both `core/screenact.py` and
    `actions/computer_control.py` — one implementation, not a second control
    stack. It adds three things on top of "set the pointer at x, y":

      * an eased, shallow arc. The cursor accelerates out of its old position,
        bends a little off the straight line, and settles on the target instead
        of stopping abruptly. The bend is at most a few dozen pixels and is
        deterministic, so the same call always takes the same path.
      * yielding to a real hand. While travelling, before every step the
        pointer is compared with where the last step put it. If it is not there
        any more — the user grabbed the mouse — the travel aborts with
        `cancelled=True` instead of dragging the pointer away from them. The
        caller turns that into an honest refusal and does not click.
      * a testable seam. `glide()` takes a driver with `position()` and
        `move_to()`, plus `sleep` and `clock`, so the path, the timing and the
        cancellation rule are unit-tested without moving the real pointer.

NO QT
    Nothing here draws. "Visible intent" — the targeting reticle that appears
    at the destination before the input lands — is a HUD surface driven through
    `player.cursor_target(...)` from `ui.py` (a signal, never a widget call).
"""
from __future__ import annotations

import math
import time
from dataclasses import dataclass
from typing import Any, Callable

MIN_DURATION = 0.12       # short hops still need a beat to read as movement
MAX_DURATION = 0.42       # never make the user wait on a long cross-screen hop
BASE_DURATION = 0.10
SECONDS_PER_PIXEL = 0.00022
MIN_STEPS = 8
MAX_STEPS = 36
STEP_PIXELS = 28.0
ARC_FRACTION = 0.10
ARC_MIN = 8.0
ARC_MAX = 48.0
USER_MOVE_PX = 8          # farther than this from the last commanded point = a real hand


def ease(t: float) -> float:
    """Smoothstep: zero velocity at both ends, gentle in the middle."""
    try:
        t = float(t)
    except (TypeError, ValueError):
        return 0.0
    t = max(0.0, min(1.0, t))
    return t * t * (3.0 - 2.0 * t)


def duration_for(distance: float, *, minimum: float = MIN_DURATION,
                 maximum: float = MAX_DURATION) -> float:
    """Seconds a glide over `distance` pixels should take. Never raises."""
    try:
        d = abs(float(distance or 0.0))
    except (TypeError, ValueError):
        d = 0.0
    if d <= 0.5:
        return 0.0
    low, high = sorted((max(0.0, float(minimum)), max(0.0, float(maximum))))
    return max(low, min(high, BASE_DURATION + d * SECONDS_PER_PIXEL))


def steps_for(distance: float, *, minimum: int = MIN_STEPS,
              maximum: int = MAX_STEPS) -> int:
    """How many intermediate points to sample along a move. Never raises."""
    try:
        d = abs(float(distance or 0.0))
    except (TypeError, ValueError):
        d = 0.0
    low = max(1, min(MAX_STEPS, int(minimum)))
    high = max(low, min(MAX_STEPS, int(maximum)))
    n = int(round(d / STEP_PIXELS))
    return max(low, min(high, n))


def arc_points(start: tuple[int, int], end: tuple[int, int],
               steps: int | None = None, *,
               bend: float | None = None) -> list[tuple[int, int]]:
    """The points a glide visits, excluding `start` and ending exactly at `end`.

    The path is the straight line eased with smoothstep, plus a shallow
    perpendicular bulge that is zero at both ends and largest in the middle.
    A zero-length move returns just the destination.
    """
    sx, sy = int(round(float(start[0]))), int(round(float(start[1])))
    ex, ey = int(round(float(end[0]))), int(round(float(end[1])))
    dx, dy = ex - sx, ey - sy
    dist = math.hypot(dx, dy)
    if dist < 0.5:
        return [(ex, ey)]
    if steps is None:
        steps = steps_for(dist)
    n = max(1, min(MAX_STEPS, int(steps)))
    if bend is None:
        bend = max(ARC_MIN, min(ARC_MAX, dist * ARC_FRACTION))
    try:
        bend = float(bend)
    except (TypeError, ValueError):
        bend = 0.0
    # Perpendicular unit vector, always rotated the same way, so a rightward
    # move bows slightly downward and a downward move bows slightly left.
    nx, ny = -dy / dist, dx / dist
    pts: list[tuple[int, int]] = []
    for i in range(1, n + 1):
        t = i / n
        e = ease(t)
        bulge = math.sin(math.pi * t) * bend
        x = sx + dx * e + nx * bulge
        y = sy + dy * e + ny * bulge
        if i < n:
            pts.append((int(round(x)), int(round(y))))
    pts.append((ex, ey))
    return pts


@dataclass
class Move:
    """The outcome of one glide. Truthful about aborts: ok is False then."""

    ok: bool
    start: tuple[int, int]
    end: tuple[int, int]              # where the pointer actually is afterwards
    planned: tuple[int, int]          # where we were asked to go
    steps: int = 0
    duration: float = 0.0
    cancelled: bool = False           # a hand took the mouse; nothing more was sent
    user_moved: bool = False
    failsafe: bool = False            # pyautogui's corner abort
    error: str = ""


class _PyAutoGuiDriver:
    """The real pointer, through the same configured pyautogui as screenact."""

    def __init__(self):
        from core import screenact
        self._gui = screenact.pyautogui

    def position(self) -> tuple[int, int]:
        p = self._gui.position()
        return int(p[0]), int(p[1])

    def move_to(self, x: int, y: int) -> None:
        self._gui.moveTo(int(x), int(y), _pause=False)


def _default_driver() -> Any:
    return _PyAutoGuiDriver()


def _is_failsafe(exc: BaseException) -> bool:
    return type(exc).__name__ == "FailSafeException"


def user_position(driver: Any = None) -> tuple[int, int] | None:
    """Where the pointer is right now, or None if that cannot be read."""
    try:
        d = driver if driver is not None else _default_driver()
        p = d.position()
        return int(p[0]), int(p[1])
    except Exception:
        return None


def glide(x: int, y: int, *, duration: float | None = None,
          steps: int | None = None, driver: Any = None,
          sleep: Callable[[float], None] = time.sleep,
          clock: Callable[[], float] = time.monotonic,
          interruptible: bool = True, bend: float | None = None) -> Move:
    """Move the pointer to (x, y) along an eased arc, yielding to a real hand.

    Never raises. If the user moves the mouse while the cursor is travelling,
    the glide stops where it is and returns ok=False, cancelled=True,
    user_moved=True; the caller must not click.
    """
    try:
        tx, ty = int(round(float(x))), int(round(float(y)))
    except (TypeError, ValueError) as e:
        return Move(False, (0, 0), (0, 0), (0, 0), error=f"bad target: {e}")

    try:
        d = driver if driver is not None else _default_driver()
        sx, sy = d.position()
        sx, sy = int(sx), int(sy)
    except Exception as e:
        return Move(False, (0, 0), (0, 0), (tx, ty), failsafe=_is_failsafe(e),
                    error=str(e) or type(e).__name__)

    dist = math.hypot(tx - sx, ty - sy)
    if dist < 1.0:
        try:
            d.move_to(tx, ty)
        except Exception as e:
            return Move(False, (sx, sy), (sx, sy), (tx, ty),
                        failsafe=_is_failsafe(e),
                        error=str(e) or type(e).__name__)
        return Move(True, (sx, sy), (tx, ty), (tx, ty), steps=1, duration=0.0)

    pts = arc_points((sx, sy), (tx, ty), steps, bend=bend)
    n = len(pts)
    if duration is None:
        dur = duration_for(dist)
    else:
        try:
            dur = max(0.0, float(duration))
        except (TypeError, ValueError):
            dur = duration_for(dist)
    dt = dur / n if n else 0.0
    try:
        started = clock()
    except Exception:
        started = 0.0
    last = (sx, sy)
    sent = 0
    try:
        for i, (px, py) in enumerate(pts):
            if interruptible and i > 0:
                cur = d.position()
                cx, cy = int(cur[0]), int(cur[1])
                if (abs(cx - last[0]) > USER_MOVE_PX
                        or abs(cy - last[1]) > USER_MOVE_PX):
                    return Move(
                        False, (sx, sy), (cx, cy), (tx, ty),
                        steps=sent, duration=_elapsed(clock, started),
                        cancelled=True, user_moved=True,
                        error="the user moved the mouse while the cursor was "
                              "travelling")
            d.move_to(px, py)
            last = (px, py)
            sent += 1
            if i < n - 1 and dt > 0:
                try:
                    target_at = started + dt * (i + 1)
                    remain = target_at - clock()
                except Exception:
                    remain = dt
                if remain > 0:
                    sleep(remain)
    except Exception as e:
        cx, cy = last
        try:
            cur = d.position()
            cx, cy = int(cur[0]), int(cur[1])
        except Exception:
            pass
        return Move(False, (sx, sy), (cx, cy), (tx, ty),
                    steps=sent, duration=_elapsed(clock, started),
                    failsafe=_is_failsafe(e),
                    error=str(e) or type(e).__name__)

    return Move(True, (sx, sy), (tx, ty), (tx, ty),
                steps=n, duration=_elapsed(clock, started))


def _elapsed(clock: Callable[[], float], started: float) -> float:
    try:
        return max(0.0, float(clock()) - float(started))
    except Exception:
        return 0.0
