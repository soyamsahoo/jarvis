"""actions/history.py — "what did we say about that?"

`recall_memory` answers "what do you know about me?" from facts.
This answers "what did we decide last week?" from the conversation itself.
They are different stores with different failure modes, so they are different
tools: conflating them made the model search a fact file for a sentence it had
heard once and conclude it had never been said.
"""
from __future__ import annotations

from memory import episodes


def _number(value, default: float, low: float, high: float) -> float:
    try:
        n = float(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, n))


def recall_history(parameters: dict, player=None) -> str:
    """Search past conversation turns. Never raises, never blocks on the model."""
    try:
        p = parameters or {}
        query = str(p.get("query") or "").strip()
        days_raw = p.get("days")
        days = _number(days_raw, 0, 0, 3650) if days_raw not in (None, "") else None
        limit = int(_number(p.get("limit"), 8, 1, 30))

        if query:
            rows = episodes.search(query, limit=limit, days=days)
            if not rows:
                window = f" in the last {int(days)} days" if days else ""
                return (f"I found nothing in our past conversations about "
                        f"'{query}'{window}.")
            header = f"Past conversation matching '{query}':"
        else:
            rows = episodes.recent(limit, days=days)
            if not rows:
                return "I have not recorded any conversation yet."
            header = "Most recent conversation:"

        text = episodes.format_rows(rows, header)
        if player is not None:
            try:
                player.write_log(f"HISTORY: {len(rows)} turn(s) recalled")
            except Exception:
                pass
        return text
    except Exception as e:
        return f"I could not read the conversation history just now: {e}"


TOOL = {
    "name": "recall_history",
    "description": (
        "Search what was actually said in earlier conversations, including "
        "previous sessions. Use this when the user refers to something from "
        "before — 'last time', 'the other day', 'what did we decide about X', "
        "'you told me Y' — instead of saying you do not remember. It searches "
        "the conversation text, not stored facts: for names and preferences "
        "use recall_memory, and for current information use web_search. "
        "An empty query returns the most recent turns."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "query": {
                "type": "STRING",
                "description": (
                    "Words to look for, in English. Every word must appear in "
                    "the turn for it to match, so use two or three distinctive "
                    "terms rather than a whole sentence."
                ),
            },
            "days": {
                "type": "NUMBER",
                "description": "Only look back this many days. Omit for all time.",
            },
            "limit": {
                "type": "NUMBER",
                "description": "How many turns to return, 1-30. Defaults to 8.",
            },
        },
        "required": [],
    },
    "handler": recall_history,
    "tier": "core",
}
