"""actions/memory.py - correct, forget, and explain what JARVIS remembers.

`save_memory` and `recall_memory` are inline tools in main.py because they sit
on the hot path of every conversation. This file is the slower, deliberate side
of the same store: the user says a fact is wrong, asks to forget it, or asks
why the assistant believes it. Keeping it as an action means main.py does not
grow another branch for each verb.

The important promise is that a correction is not a silent overwrite. The old
value is kept in the entry's history (bounded), stamped with when and where it
came from, so "why did you think that?" has a real answer.
"""
from __future__ import annotations

from memory import memory_manager as memory


def _matches(key: str) -> list[tuple[str, str]]:
    """Exact key matches across categories, for a forget without a category."""
    wanted = str(key or "").strip().lower()
    if not wanted:
        return []
    found: list[tuple[str, str]] = []
    for cat, items in memory.load_memory().items():
        if not isinstance(items, dict):
            continue
        for k in items:
            if str(k).strip().lower() == wanted:
                found.append((cat, k))
    return found


def _candidates(key: str) -> list[str]:
    """A few near-matches, to help the model ask instead of guessing."""
    wanted = str(key or "").strip().lower()
    if not wanted:
        return []
    out: list[str] = []
    for row in memory.all_entries_for_ui():
        if wanted in row["key"].lower() or wanted in str(row["value"]).lower():
            out.append(f"{row['category']}/{row['key']}")
        if len(out) >= 5:
            break
    return out


def memory_manage(parameters: dict, player=None) -> str:
    """Correct, forget, explain, or list a stored fact. Never raises."""
    try:
        p = parameters or {}
        action = str(p.get("action") or "list").strip().lower()
        category = str(p.get("category") or "").strip().lower()
        key = str(p.get("key") or "").strip()
        query = str(p.get("query") or key).strip()
        value = str(p.get("value") or "").strip()
        reason = str(p.get("reason") or "").strip()

        if action in ("list", "search"):
            return memory.search_memory(query, limit=15)

        if action == "why":
            if not query:
                return "Tell me which fact you want explained."
            return memory.explain_memory(query, category)

        if action == "correct":
            if not key or not value:
                return "A correction needs both the fact's key and its new value."
            if not category:
                found = _matches(key)
                if len(found) == 1:
                    category = found[0][0]
                elif len(found) > 1:
                    return ("That key is stored in more than one category: "
                            + ", ".join(c for c, _ in found)
                            + ". Tell me which one.")
                else:
                    category = "notes"
            result = memory.correct(key, value, category, reason)
            if player is not None:
                try:
                    player.write_log(f"MEMORY: {result}")
                except Exception:
                    pass
            return result

        if action == "forget":
            if not key:
                return "Tell me which fact to forget."
            if category:
                result = memory.forget(key, category)
                if player is not None:
                    try:
                        player.write_log(f"MEMORY: {result}")
                    except Exception:
                        pass
                return result
            found = _matches(key)
            if not found:
                near = _candidates(key)
                if near:
                    return ("I could not find an exact match. Did you mean: "
                            + ", ".join(near) + "?")
                return f"I have nothing stored under '{key}'."
            if len(found) > 1:
                return ("That key exists in more than one category: "
                        + ", ".join(c for c, _ in found)
                        + ". Tell me which one to forget.")
            result = memory.forget(found[0][1], found[0][0])
            if player is not None:
                try:
                    player.write_log(f"MEMORY: {result}")
                except Exception:
                    pass
            return result

        return "Use action correct, forget, why, or list."

    except Exception as e:
        return f"I could not reach memory just now: {e}"


TOOL = {
    "name": "memory_manage",
    "description": (
        "Correct, forget, explain, or list a long-term fact about the user. "
        "Use action=correct whenever they say a remembered fact is wrong, "
        "outdated, or no longer true - this keeps the old value in history "
        "instead of pretending it was always different. Use action=forget when "
        "they ask you to forget something. Use action=why when they ask how you "
        "know something or where a fact came from. Use action=list to show what "
        "is stored. Do NOT use this to store a new fact: that is save_memory."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "correct, forget, why, or list.",
                "enum": ["correct", "forget", "why", "list"],
            },
            "category": {
                "type": "STRING",
                "description": (
                    "identity, preferences, projects, relationships, wishes, or "
                    "notes. Optional when the key is unique across categories."
                ),
            },
            "key": {
                "type": "STRING",
                "description": "The stored fact's short key, such as favorite_food.",
            },
            "value": {
                "type": "STRING",
                "description": "For correct: the new value, in English.",
            },
            "query": {
                "type": "STRING",
                "description": "For why or list: a word to search for. Defaults to key.",
            },
            "reason": {
                "type": "STRING",
                "description": (
                    "For correct: why it changed, if the user gave a reason. "
                    "Stored with the correction."
                ),
            },
        },
        "required": ["action"],
    },
    "handler": memory_manage,
    "tier": "core",
}
