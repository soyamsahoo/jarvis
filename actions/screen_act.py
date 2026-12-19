"""actions/screen_act.py — the hands: act on a control the screen actually shows.

`core/screenact.py` already knows how to aim: it resolves an element to its
logical centre, refuses disabled controls, password fields, the assistant's own
window and points off every monitor, moves the pointer with a short glide and
delivers text as Unicode characters rather than guessed key presses. This file
is the tool wrapper around it.

HOW A CALLER NAMES A TARGET
    id       the small integer screen_look just printed (checked against the
             remembered reading; see actions/_screen.py for the staleness rule)
    target   a control's name — the screen is read fresh and matched by label
    x, y     explicit coordinates, last resort (always reported as origin
             "vision", because a coordinate is a guess where an element is not)
    none     for `type` (types into the focused field) and `scroll` (scrolls
             at the pointer), or for `press` and `focus`

A SUCCESSFUL CALL MEANS THE INPUT WAS DELIVERED, NOT THAT IT WORKED
    A click that lands on a disabled-looking button still returns. So success
    is reported as `status=unverified` with an instruction to call screen_look
    and check; a refusal is reported with core/outcome.failed() so the model
    tells the user what did not happen and why.
"""
from __future__ import annotations

from core import outcome, screenact
from actions import _screen

_ACTIONS = ("click", "double_click", "right_click", "hover", "drag",
            "type", "press", "scroll", "focus")
_DIRECTIONS = ("up", "down", "left", "right")


def _int(value, default: int, low: int, high: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def _intent(player, target, action: str) -> None:
    """Show the targeting marker where the hands are about to land.

    Thread-safe: only calls `player.cursor_target()`, which emits a signal to
    the Qt thread; this module never touches a widget. The marker is
    informational — if the HUD cannot show it, the action still happens.
    """
    if player is None or target is None:
        return
    fn = getattr(player, "cursor_target", None)
    if not callable(fn):
        return
    try:
        if isinstance(target, screenact.Point):
            x, y, label = target.x, target.y, target.label
        else:
            x, y = target.center
            label = str(getattr(target, "label", "") or "")
        caption = " ".join(f"{action.replace('_', ' ')} {label}".split())[:48]
        fn(int(x), int(y), caption)
    except Exception:
        pass


def _act_text(action: str, act) -> str:
    """Turn a core.screenact.Act into the line the model reads."""
    if not act.ok:
        facts = {}
        if getattr(act, "target", ""):
            facts["target"] = str(act.target)[:80]
        return outcome.failed(
            act.action or action or "screen_act",
            act.error or act.detail or "the action was refused by the system",
            **facts,
        )
    parts = ["status=unverified", f"action={act.action}"]
    if act.target:
        parts.append(f'target="{str(act.target)[:80]}"')
    if act.point and act.point != (0, 0):
        parts.append(f"at={act.point[0]},{act.point[1]}")
    if act.origin:
        parts.append(f"via={act.origin}")
    if act.detail:
        parts.append(f'detail="{str(act.detail)[:120]}"')
    line = " ".join(parts)
    if act.warnings:
        line += " warning=" + "; ".join(str(w) for w in act.warnings)
    return line + (" -- input was sent; call screen_look to confirm the result "
                   "before saying it is done.")


def _need_target(action: str, parameters: dict):
    """(target, error_line). error_line is a ready-to-return tool result."""
    if not _screen.has_target_spec(parameters):
        return None, outcome.failed(
            action,
            "no target was given; pass an id from screen_look, a target name, "
            "or x and y coordinates",
        )
    target, refusal = _screen.resolve(parameters)
    if target is None:
        return None, outcome.failed(action, refusal or "the target could not be found")
    return target, ""


def _optional_target(action: str, parameters: dict):
    """Like _need_target, but "nothing given" is allowed -> (None, "")."""
    if not _screen.has_target_spec(parameters):
        return None, ""
    target, refusal = _screen.resolve(parameters)
    if target is None:
        return None, outcome.failed(action, refusal or "the target could not be found")
    return target, ""


def _destination(action: str, parameters: dict):
    """The drop point for drag: to_id / to_target / to_x+to_y -> (target, err)."""
    spec: dict = {}
    if parameters.get("to_id") not in (None, ""):
        spec["id"] = parameters.get("to_id")
    elif parameters.get("to_target") not in (None, ""):
        spec["target"] = parameters.get("to_target")
        if parameters.get("to_role") not in (None, ""):
            spec["role"] = parameters.get("to_role")
    elif (parameters.get("to_x") not in (None, "")
          or parameters.get("to_y") not in (None, "")):
        if (parameters.get("to_x") in (None, "")
                or parameters.get("to_y") in (None, "")):
            return None, outcome.failed(
                action, "give both to_x and to_y for the drop point, or neither")
        spec["x"], spec["y"] = parameters.get("to_x"), parameters.get("to_y")
    else:
        return None, outcome.failed(
            action, "no drop point was given; pass to_id from screen_look, "
                    "to_target, or to_x and to_y")
    target, refusal = _screen.resolve(spec)
    if target is None:
        return None, outcome.failed(
            action, refusal or "the drop target could not be found")
    return target, ""


def screen_act(parameters: dict, player=None) -> str:
    """Act on the screen through core/screenact. Never raises."""
    action = ""
    try:
        p = parameters if isinstance(parameters, dict) else {}
        action = " ".join(str(p.get("action") or "").split()).lower()
        if not action:
            return outcome.failed("screen_act", "no action was given")
        if action not in _ACTIONS:
            return outcome.failed(
                action, f"unknown screen action; use one of: {', '.join(_ACTIONS)}")

        # Never click, type into or read a blacklisted window. "focus" is
        # exempt: bringing another app forward is how the user leaves one.
        if action != "focus":
            _app, _title = _screen.foreground_now()
            from core import privacy
            if privacy.is_private(_app, _title):
                return outcome.failed(action, privacy.refusal_text())

        if action in ("click", "double_click", "right_click"):
            target, err = _need_target(action, p)
            if err:
                return err
            _intent(player, target, action)
            if action == "double_click":
                act = screenact.click(target, clicks=2)
            elif action == "right_click":
                act = screenact.click(target, button="right", clicks=1)
            else:
                act = screenact.click(target, clicks=1)
            return _act_text(action, act)

        if action == "hover":
            target, err = _need_target(action, p)
            if err:
                return err
            _intent(player, target, action)
            return _act_text(action, screenact.hover(target))

        if action == "drag":
            start, err = _need_target(action, p)
            if err:
                return err
            end, err = _destination(action, p)
            if err:
                return err
            _intent(player, start, action)
            try:
                duration = float(p.get("duration", 0.45))
            except (TypeError, ValueError):
                duration = 0.45
            duration = max(0.1, min(5.0, duration))
            return _act_text(action, screenact.drag(
                start, end, duration=duration))

        if action == "type":
            text = p.get("text")
            text = "" if text is None else str(text)
            clear_first = bool(p.get("clear_first"))
            if not text.strip() and not clear_first:
                return outcome.failed("type", "there was no text to type")
            target, err = _optional_target(action, p)
            if err:
                return err
            if target is not None:
                _intent(player, target, action)
            return _act_text(action, screenact.type_text(
                text, target=target, clear_first=clear_first))

        if action == "press":
            keys = str(p.get("keys") or p.get("key") or "").strip()
            if not keys:
                return outcome.failed(
                    "press", "no key was given; put a key or chord like "
                             "'enter' or 'ctrl+s' in keys")
            return _act_text(action, screenact.press(
                keys, presses=_int(p.get("presses"), 1, 1, 50)))

        if action == "scroll":
            direction = str(p.get("direction") or "down").strip().lower()
            if direction not in _DIRECTIONS:
                direction = "down"
            target, err = _optional_target(action, p)
            if err:
                return err
            if target is not None:
                _intent(player, target, action)
            return _act_text(action, screenact.scroll(
                direction, _int(p.get("amount"), 3, 1, 20), target=target))

        # focus
        name = " ".join(str(
            p.get("target") or p.get("app") or p.get("text") or "").split())
        if not name:
            return outcome.failed(
                "focus", "no application was named; put its name in target")
        return _act_text(action, screenact.focus_app(name))

    except Exception as e:
        return outcome.failed(
            action or "screen_act", f"the action could not be carried out: {e}")


TOOL = {
    "name": "screen_act",
    "description": (
        "Act on what is on the computer screen: click, double_click, "
        "right_click, hover, drag, type text, press a key, scroll, or focus "
        "an application. Name the control with `id` from the most recent "
        "screen_look (preferred), or `target` — its visible name, which is "
        "looked up on a fresh reading — or `x`/`y` only when no control can be "
        "read. For drag, the start is id/target/x,y and the drop point is "
        "to_id (from the same screen_look), to_target, or to_x and to_y. "
        "For type, `text` is what to type; without a target it types "
        "into the focused field. For press, `keys` is the key or chord "
        "('enter', 'ctrl+s'). For focus, put the application name in "
        "`target`. Clicking or typing into password fields and into the "
        "assistant's own window is refused. A successful reply means the "
        "input was sent, NOT that it worked: call screen_look to verify the "
        "result before telling the user it is done."
    ),
    "brief": (
        "Click/hover/drag/type/press/scroll/focus on screen elements by id "
        "from screen_look, by visible target name, or by x,y. Call "
        "screen_look afterwards to verify."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "enum": list(_ACTIONS),
                "description": (
                    "click | double_click | right_click | hover | drag | "
                    "type | press | scroll | focus"
                ),
            },
            "id": {
                "type": "INTEGER",
                "description": (
                    "Element id from the most recent screen_look. Preferred "
                    "over target and x/y."
                ),
            },
            "target": {
                "type": "STRING",
                "description": (
                    "Visible name of the control to act on (matched on a "
                    "fresh screen reading), or the application name for "
                    "action='focus'."
                ),
            },
            "role": {
                "type": "STRING",
                "description": (
                    "Optional role to narrow a target lookup, e.g. button, "
                    "edit, link, tab, menuitem."
                ),
            },
            "to_id": {
                "type": "INTEGER",
                "description": (
                    "For action='drag': element id from the same screen_look "
                    "as the drop point."
                ),
            },
            "to_target": {
                "type": "STRING",
                "description": (
                    "For action='drag': visible name of the control to drop "
                    "onto."
                ),
            },
            "to_role": {
                "type": "STRING",
                "description": (
                    "For action='drag' with to_target: optional role to "
                    "narrow the lookup."
                ),
            },
            "to_x": {
                "type": "INTEGER",
                "description": (
                    "For action='drag': X coordinate of the drop point."
                ),
            },
            "to_y": {
                "type": "INTEGER",
                "description": (
                    "For action='drag': Y coordinate of the drop point."
                ),
            },
            "duration": {
                "type": "NUMBER",
                "description": (
                    "For action='drag': seconds the drag takes, 0.1-5 "
                    "(default 0.45)."
                ),
            },
            "text": {
                "type": "STRING",
                "description": "For action='type': the text to type.",
            },
            "clear_first": {
                "type": "BOOLEAN",
                "description": (
                    "For action='type': clear the field before typing "
                    "(needs a target). Defaults to false."
                ),
            },
            "keys": {
                "type": "STRING",
                "description": (
                    "For action='press': a key or chord such as 'enter', "
                    "'esc', 'tab', 'ctrl+s', 'alt+tab'."
                ),
            },
            "presses": {
                "type": "INTEGER",
                "description": "For action='press': how many times, 1-50.",
            },
            "direction": {
                "type": "STRING",
                "enum": list(_DIRECTIONS),
                "description": "For action='scroll': up | down | left | right.",
            },
            "amount": {
                "type": "INTEGER",
                "description": "For action='scroll': wheel notches, 1-20 (default 3).",
            },
            "x": {
                "type": "INTEGER",
                "description": "X coordinate (screen pixels) — use only if no control can be found.",
            },
            "y": {
                "type": "INTEGER",
                "description": "Y coordinate (screen pixels) — use with x.",
            },
        },
        "required": ["action"],
    },
    "handler": screen_act,
}
