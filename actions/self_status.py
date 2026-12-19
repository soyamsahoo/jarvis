"""actions/self_status.py — answer questions about JARVIS itself, from live facts.

"What can you do?", "how do you work?", "what needs my permission?", "what are
your limits?" all read from core/selfmodel.py, so the answer matches the tools,
permissions and connections that actually exist right now.
"""
from __future__ import annotations

from core import selfmodel

_ACTIONS = {
    "report": "report", "status": "report", "full": "report",
    "state": "state", "now": "state",
    "capabilities": "capabilities", "capability": "capabilities",
    "tools": "capabilities", "abilities": "capabilities", "can": "capabilities",
    "permissions": "permissions", "permission": "permissions",
    "approval": "permissions", "approvals": "permissions",
    "limits": "limits", "boundaries": "limits",
}


def self_status(parameters: dict, player=None) -> str:
    try:
        p = parameters if isinstance(parameters, dict) else {}
        raw = str(p.get("action") or p.get("topic") or "report").strip().lower()
        action = _ACTIONS.get(raw, "")
        if not action:
            return (f"Unknown action '{raw}'. Use report, state, capabilities, "
                    "permissions or limits.")
        if action == "capabilities":
            return selfmodel.capabilities_text()
        if action == "permissions":
            return selfmodel.permissions_text()
        if action == "limits":
            return selfmodel.limits_text()
        if action == "state":
            return selfmodel.state_text()
        return selfmodel.report()
    except Exception as e:
        return f"Self-report failed: {type(e).__name__}."


TOOL = {
    "name": "self_status",
    "description": (
        "Answers questions about JARVIS itself from live facts: what it can do "
        "right now, which services are connected, what is running, what needs "
        "the user's explicit approval and what this machine does not allow. "
        "Use when the user asks 'what can you do?', 'can you do X?', 'how do "
        "you work?', 'what are your limits?' or about your own state. "
        "Actions: report (full) | state (one line) | capabilities (every tool) "
        "| permissions (approval rules) | limits (what is out of reach)."
    ),
    "brief": ("Describes JARVIS itself: capabilities, permissions, limits and live state."),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "report | state | capabilities | permissions | limits",
            },
        },
        "required": ["action"],
    },
    "handler": self_status,
}
