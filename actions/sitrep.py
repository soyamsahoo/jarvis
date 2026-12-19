"""actions/sitrep.py — "give me a situation report."

The full-screen Command Centre is a visual surface, not a tool result: the
model cannot draw it. So this action has two halves — tell the UI to raise the
overlay through the thread-safe `player.show_sitrep()` signal, and return the
spoken summary for the model to say in the user's own language.
"""
from __future__ import annotations

from core import sitrep as _sitrep


def show_sitrep(parameters: dict, player=None) -> str:
    """Open the SITREP overlay when a UI is attached and return its summary.

    Never raises. A UI that refuses the overlay costs the screen, not the
    answer — the spoken summary is still returned.
    """
    try:
        data = _sitrep.gather()
        text = _sitrep.summary(data)
        if player is not None:
            fn = getattr(player, "show_sitrep", None)
            if callable(fn):
                try:
                    fn()
                except Exception as e:
                    print(f"[SITREP] overlay request failed: {e}")
        return text
    except Exception as e:
        return f"I could not assemble a situation report just now: {e}"


TOOL = {
    "name": "show_sitrep",
    "description": (
        "Open the full-screen command centre and report the current situation: "
        "what the user is doing now, system telemetry, armed watches, "
        "background tasks, routines, remembered facts and recent activity, "
        "plus a short spoken summary. Use it when the user asks for a status "
        "report, a sitrep, a briefing on everything, 'what's going on', or "
        "'what are you working on' — the screen opens automatically. It is "
        "read-only; do not call it after every single tool."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {},
        "required": [],
    },
    "handler": show_sitrep,
}
