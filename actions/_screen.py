"""actions/_screen.py — the state shared by screen_look and screen_act.

Not an action itself (the leading underscore keeps it out of the registry).

WHY THIS FILE EXISTS
    `screen_look` hands the model a list of controls with small integer ids.
    An id is an index into the View that produced it and means nothing outside
    that View, so the next call needs BOTH the last reading and the rule for
    when it is no longer safe to act on it.

    The rule is deliberately strict, because a stale click is the one mistake
    in a screen agent that cannot be taken back:

      * id, same foreground window, reading younger than STALE_SECONDS
            -> use the element as read
      * id, same foreground window, older reading
            -> read the screen again and find the same control by label + role
               (its coordinates may have moved; its identity should not have)
      * id, foreground window has CHANGED (another app, or a new dialog is on
        top) or the control is gone
            -> refuse and ask for a fresh screen_look. Acting on the old
               coordinates would be clicking whatever now occupies them.
      * target text
            -> always read the screen fresh and match by label (and role)

    Coordinates are the last resort and always carry origin="vision", which
    core/screenact.py records on the Act so a wrong click can be traced back to
    whether the point was read from the tree or guessed from a picture.
"""
from __future__ import annotations

import threading
import time
from dataclasses import replace

from core import screenview
from core.appidentity import fold

STALE_SECONDS = 20.0

_lock = threading.RLock()
_last: tuple[screenview.View, float] | None = None

# What a model (or a person) is likely to type for a role, mapped onto the
# small English vocabulary core/screenview.py uses. Keys are already folded:
# lowercase, spaces/underscores/dashes removed.
_ROLE_ALIASES = {
    "btn": "button", "pushbutton": "button", "splitbutton": "button",
    "input": "edit", "textbox": "edit", "textfield": "edit", "textinput": "edit",
    "field": "edit", "entry": "edit", "searchbox": "edit",
    "hyperlink": "link", "anchor": "link",
    "dropdown": "combobox", "select": "combobox", "combo": "combobox",
    "check": "checkbox", "tickbox": "checkbox",
    "radio": "radio", "radiobutton": "radio",
    "menuitem": "menuitem", "listitem": "listitem", "tabitem": "tab",
    "text": "text", "label": "text", "statictext": "text",
    "dialog": "dialog", "window": "window", "image": "image", "icon": "image",
    "slider": "slider", "scrollbar": "scrollbar",
}


def normalise_role(value) -> str:
    """Fold a role name the way the viewer names roles. Empty when not given."""
    raw = str(value or "").strip().lower()
    key = raw.replace(" ", "").replace("_", "").replace("-", "")
    if not key:
        return ""
    return _ROLE_ALIASES.get(key, key)


def remember(view: screenview.View) -> None:
    global _last
    with _lock:
        _last = (view, time.monotonic())


def last() -> tuple[screenview.View, float] | None:
    with _lock:
        return _last


def forget() -> None:
    """Drop the remembered view. For tests and for a closed session."""
    global _last
    with _lock:
        _last = None


def filtered(view: screenview.View, elements) -> screenview.View:
    """A copy of `view` carrying only `elements` but the same metadata."""
    return replace(view, elements=list(elements))


def foreground_now() -> tuple[str, str]:
    """(app, title) with no tree walk and no exception. One cheap OS call."""
    try:
        app, title, _pid, _handle = screenview._foreground()
        return str(app or ""), str(title or "")
    except Exception:
        return "", ""


def _same_window(view: screenview.View, app: str, title: str) -> bool:
    return (str(view.app or "").strip().lower() == app.strip().lower()
            and str(view.title or "").strip() == title.strip())


def _where(app: str, title: str) -> str:
    app = str(app or "").strip() or "the screen"
    title = " ".join(str(title or "").split())[:80]
    return f"{app} — {title}" if title else app


def has_target_spec(parameters: dict) -> bool:
    """Did the caller name a target at all (id, target text, or x/y)?"""
    p = parameters if isinstance(parameters, dict) else {}
    return any(p.get(k) not in (None, "") for k in ("id", "target", "x", "y"))


def resolve(parameters: dict) -> tuple[object | None, str]:
    """Resolve id / target / x,y into a View Element or a Point.

    Returns (target, refusal). Both are None/"" when no target was given at
    all — callers that need one say so themselves; callers for which a target
    is optional (type into the focused field, scroll at the pointer) proceed.
    On refusal `target` is None and the second value is a sentence to show.
    """
    p = parameters if isinstance(parameters, dict) else {}

    raw_id = p.get("id")
    if raw_id not in (None, ""):
        try:
            eid = int(raw_id)
        except (TypeError, ValueError):
            return None, "The element id must be a number from screen_look."
        return _by_id(eid)

    text = " ".join(str(p.get("target") or "").split())
    if text:
        return _by_text(text, normalise_role(p.get("role")))

    raw_x, raw_y = p.get("x"), p.get("y")
    if raw_x not in (None, "") or raw_y not in (None, ""):
        if raw_x in (None, "") or raw_y in (None, ""):
            return None, "Give both x and y for a coordinate target, or neither."
        try:
            xi, yi = int(round(float(raw_x))), int(round(float(raw_y)))
        except (TypeError, ValueError):
            return None, "x and y must both be whole numbers."
        from core.screenact import Point
        return Point(xi, yi, origin="vision", label=""), ""

    return None, ""


def _by_id(eid: int) -> tuple[object | None, str]:
    entry = last()
    if entry is None:
        return None, ("Nothing has been read from the screen yet; call screen_look "
                      "first, or pass target=\"the control's name\" instead of an id.")
    view, stamp = entry
    el = view.by_id(eid)
    if el is None:
        return None, (f"Element id {eid} was not in the last screen reading "
                      f"({len(view.elements)} elements); call screen_look again for current ids.")

    app, title = foreground_now()
    if not _same_window(view, app, title):
        return None, (f"The foreground window changed since that reading (now in "
                      f"{_where(app, title)}); call screen_look again for current elements.")

    if time.monotonic() - stamp <= STALE_SECONDS:
        return el, ""

    # Same window, old reading: the layout may have moved. Re-read and find the
    # same control by identity rather than trusting yesterday's rectangle.
    fresh = screenview.look()
    remember(fresh)
    if fresh.app and (str(fresh.app).strip().lower() != app.strip().lower()
                      or str(fresh.title or "").strip() != title.strip()):
        return None, (f"The screen changed while I was re-reading it (now in "
                      f"{_where(fresh.app, fresh.title)}); call screen_look again.")
    label = fold(el.label)
    if not label:
        return None, (f"That control had no readable label to find again; "
                      f"call screen_look and pick it from the fresh list.")
    same = [e for e in fresh.elements
            if e.role == el.role and fold(e.label) == label]
    if not same:
        same = [e for e in fresh.elements if fold(e.label) == label]
    if not same:
        return None, (f"The screen changed since that reading and {el.label!r} is not "
                      f"there now ({_where(fresh.app, fresh.title)}). Call screen_look again.")
    cx, cy = el.center
    same.sort(key=lambda e: (e.center[0] - cx) ** 2 + (e.center[1] - cy) ** 2)
    return same[0], ""


def _by_text(text: str, role: str = "") -> tuple[object | None, str]:
    fresh = screenview.look()
    remember(fresh)
    hits = fresh.find(text, role=role, limit=3)
    if not hits:
        what = f"a {role} matching {text!r}" if role else repr(text)
        return None, (f"Nothing on screen matches {what} in "
                      f"{_where(fresh.app, fresh.title)}. Call screen_look to see "
                      f"what controls are there.")
    return hits[0], ""
