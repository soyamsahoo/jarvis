"""actions/context.py — "what am I doing right now?"

This is the question the assistant could only answer by taking a screenshot.
`core/awareness` already samples the foreground window and the idle clock in
the background, so this tool is a read of that cache: no capture, no model
request, no wait.
"""
from __future__ import annotations

from core import awareness


def _number(value, default: int, low: int, high: int) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def current_context(parameters: dict, player=None) -> str:
    """Describe the foreground window. Never raises, never blocks on the OS."""
    try:
        p = parameters or {}
        include_recent = bool(p.get("include_recent"))
        limit = _number(p.get("recent_limit"), 4, 0, 10)
        return awareness.describe(include_recent=include_recent,
                                  recent_limit=limit)
    except Exception as e:
        return f"I could not read what is in front of you just now: {e}"


TOOL = {
    "name": "current_context",
    "description": (
        "What the user is doing right now: the foreground application and "
        "window title, how long they have been in it, and whether the computer "
        "has been idle. Use it when they ask what they were working on, where "
        "they left off, or how long they have been at something — and when "
        "that answer would make your help more specific. It reads the window "
        "title only: no screenshot, no keystrokes, no browser history. Do not "
        "call it routinely or narrate it unprompted. Set include_recent=true "
        "to also hear which apps came just before this one."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "include_recent": {
                "type": "BOOLEAN",
                "description": (
                    "Also list the applications used just before the current "
                    "one. Defaults to false."
                ),
            },
            "recent_limit": {
                "type": "NUMBER",
                "description": (
                    "How many earlier apps to mention when include_recent is "
                    "true, 1-10. Defaults to 4."
                ),
            },
        },
        "required": [],
    },
    "handler": current_context,
}
