"""actions/watch.py - "tell me when..." without keeping a model in the loop.

The watch engine (core/watches.py) does the waiting. This file is the small
voice-facing surface: add a watch, list them, remove one, clear them all.

The important design choice is that the CONDITION is checked in code, not by a
model. A model that is asked to "keep an eye on Downloads" has to be called
again and again, costs money, and can hallucinate a file that is not there.
A watch is a comparison against the real filesystem/process table/window list,
and the model is only woken when the comparison changes.

Watchers work while JARVIS is running. They do not survive a machine that is
off, and they do not watch network services yet - a web page that changes is a
different feature with different privacy rules.
"""
from __future__ import annotations

from core import watches


def _format(watch: dict) -> str:
    state = "on" if watch.get("enabled") else "done"
    fired = int(watch.get("fired_count") or 0)
    tail = f", fired {fired}x" if fired else ""
    return (f"[{watch['id']}] {watch.get('summary') or ''} - "
            f"{watch.get('message') or ''} ({state}{tail})")


def watch_for(parameters: dict, player=None) -> str:
    """Add, list, remove, or clear a watch. Never raises."""
    try:
        p = parameters or {}
        action = str(p.get("action") or "list").strip().lower()

        if action == "list":
            items = watches.list_watches()
            if not items:
                return "No watches are set. Say something like: tell me when a new file appears in Downloads."
            lines = [_format(w) for w in items[:10]]
            more = len(items) - len(lines)
            if more > 0:
                lines.append(f"... and {more} more")
            return "Watches:\n" + "\n".join(lines)

        if action == "clear":
            n = watches.clear()
            return f"Cleared {n} watch{'es' if n != 1 else ''}."

        if action == "remove":
            watch_id = str(p.get("id") or "").strip()
            if watch_id:
                n = watches.remove(watch_id)
            else:
                target = str(p.get("target") or p.get("query") or "").strip()
                n = watches.remove_matching(target) if target else 0
            if not n:
                return "I could not find that watch. Ask me to list them."
            return f"Removed {n} watch{'es' if n != 1 else ''}."

        if action != "add":
            return "Use action add, list, remove, or clear."

        kind = str(p.get("kind") or "file").strip().lower()
        target = str(p.get("target") or "").strip()
        if not target:
            return ("I need a target. For a file watch, give me the folder. "
                    "For a process, the program name. For a window, part of its title.")

        watch = watches.add(
            kind,
            target,
            pattern=str(p.get("pattern") or "*").strip() or "*",
            mode=str(p.get("mode") or "").strip().lower(),
            message=str(p.get("message") or "").strip(),
            once=bool(p.get("once", True)),
        )
        if player is not None:
            try:
                player.write_log(f"WATCH: {watch.get('summary')}")
            except Exception:
                pass
        return (f"Watching: {watch.get('summary')}. "
                f"When it happens I will tell you: {watch.get('message')}")

    except Exception as e:
        return f"I could not set that watch: {e}"


TOOL = {
    "name": "watch_for",
    "description": (
        "Watches something real and tells the user when it changes, without "
        "asking a model to keep checking. Use it for requests like 'tell me "
        "when a new file appears in Downloads', 'tell me when Chrome opens', "
        "or 'tell me when a window with Steam in the title appears'. "
        "Kinds: file (folder or file path, optional pattern such as *.mp4), "
        "process (program name), window (part of a window title). Modes: file "
        "uses appear or change; process uses start or stop; window uses appear "
        "or disappear. once=true tells them the first time and then stops."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "add, list, remove, or clear.",
                "enum": ["add", "list", "remove", "clear"],
            },
            "kind": {
                "type": "STRING",
                "description": "What to watch.",
                "enum": ["file", "process", "window"],
            },
            "target": {
                "type": "STRING",
                "description": (
                    "file: a folder such as C:\\Users\\HP\\Downloads, or a file "
                    "path. process: a program name such as chrome. window: part "
                    "of a window title such as Steam."
                ),
            },
            "pattern": {
                "type": "STRING",
                "description": "For a folder watch, a glob such as *.mp4 or *.log. Default *.",
            },
            "mode": {
                "type": "STRING",
                "description": (
                    "file: appear (default) or change. process: start (default) "
                    "or stop. window: appear (default) or disappear."
                ),
            },
            "message": {
                "type": "STRING",
                "description": "What to say when it happens, in the user's words if possible.",
            },
            "once": {
                "type": "BOOLEAN",
                "description": "True (default) tells them once and stops. False keeps watching.",
            },
            "id": {
                "type": "STRING",
                "description": "For remove: the watch id from the list.",
            },
        },
        "required": ["action"],
    },
    "handler": watch_for,
    "tier": "core",
}
