"""memory/projection.py — human-auditable Markdown views of what JARVIS knows.

WHY THIS EXISTS
    A memory store the user cannot read is a black box. The requirement is
    three files anyone can open:

        memory/memory.md   current facts + recent changes, with provenance
        memory/user.md     the profile (long_term.json) + what the graph says
                           about the user
        memory/soul.md     the assistant's operating principles, including
                           exactly what it refuses to observe

    These are PROJECTIONS, not the source of truth. The knowledge graph
    (memory/graph.py) and long_term.json are authoritative; every file says so
    at the top so nobody edits a generated view expecting a change to stick.

    They are rewritten atomically (temp file + os.replace) after every
    consolidation run and every explicit graph correction, so a crash can
    never leave half a file.
"""
from __future__ import annotations

import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

from memory import graph

_BASE = Path(__file__).resolve().parent.parent
OUT_DIR = _BASE / "memory"

BANNER = ("<!-- GENERATED FILE — rewritten from memory/knowledge.db. "
          "Edits here are overwritten; change facts through JARVIS or the "
          "knowledge tool. -->")

MAX_MEMORY_CURRENT = 300
MAX_MEMORY_CLOSED = 20
MAX_USER_GRAPH = 80


def _stamp(now: float | None = None) -> str:
    ts = time.time() if now is None else float(now)
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")


def _atomic_write(path: Path, text: str) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp",
                               dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as f:
            f.write(text)
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _entry_text(raw) -> str:
    if isinstance(raw, dict):
        value = raw.get("value", "")
    else:
        value = raw
    return " ".join(str(value or "").split())


def _user_names() -> set[str]:
    names = {"user"}
    try:
        from memory import config_manager
        name = " ".join(str(config_manager.get_user_name() or "").split()).casefold()
        if name:
            names.add(name)
    except Exception:
        pass
    try:
        from memory import memory_manager
        mem = memory_manager.load_memory() or {}
        ident = mem.get("identity") if isinstance(mem, dict) else {}
        if isinstance(ident, dict):
            entry = ident.get("name")
            value = entry.get("value") if isinstance(entry, dict) else entry
            value = " ".join(str(value or "").split()).casefold()
            if value:
                names.add(value)
    except Exception:
        pass
    return {n for n in names if n}


# ── renderers ────────────────────────────────────────────────────────────────

def render_memory(now: float | None = None) -> str:
    """memory/memory.md — current facts, then what changed recently."""
    st = graph.stats()
    current = graph.query(current=True, limit=500)
    current.sort(key=lambda r: (str(r["subject"]).casefold(), -float(r["valid_from"])))
    shown = current[:MAX_MEMORY_CURRENT]

    all_rows = graph.query(current=False, limit=500)
    closed = [r for r in all_rows if not r.get("current")]
    closed.sort(key=lambda r: float(r.get("valid_to") or 0.0), reverse=True)
    closed = closed[:MAX_MEMORY_CLOSED]

    lines = [
        "# Memory",
        "",
        BANNER,
        "",
        f"_Updated {_stamp(now)} · {st.get('current', 0)} current facts across "
        f"{st.get('entities', 0)} entities · {st.get('facts', 0)} facts total in history_",
        "",
        "## Current facts",
        "",
    ]
    if shown:
        lines.extend(graph.format_fact(r) for r in shown)
        if int(st.get("current", 0)) > len(shown):
            lines.append(f"- … and {int(st['current']) - len(shown)} more in the database.")
    else:
        lines.append("_Nothing recorded yet._")

    lines += ["", "## Recently changed (no longer current)", ""]
    if closed:
        lines.extend(graph.format_fact(r) for r in closed)
    else:
        lines.append("_No fact has been superseded or retracted yet._")
    lines.append("")
    return "\n".join(lines)


def render_user(now: float | None = None) -> str:
    """memory/user.md — the hand-kept profile plus graph facts about the user."""
    lines = [
        "# User",
        "",
        BANNER,
        "",
        f"_Updated {_stamp(now)}_",
        "",
        "## Profile (memory/long_term.json)",
        "",
    ]
    profile_lines: list[str] = []
    try:
        from memory import memory_manager
        mem = memory_manager.load_memory() or {}
        order = ["identity", "preferences", "projects", "relationships", "wishes", "notes"]
        cats = [c for c in order if c in mem] + [c for c in mem if c not in order]
        for cat in cats:
            entries = mem.get(cat)
            if not isinstance(entries, dict) or not entries:
                continue
            profile_lines += [f"### {cat}", ""]
            for key, raw in entries.items():
                text = _entry_text(raw)
                if text:
                    profile_lines.append(f"- **{key}**: {text}")
            profile_lines.append("")
    except Exception as e:
        profile_lines = [f"_The profile could not be read: {e}_", ""]
    if not profile_lines:
        profile_lines = ["_The profile is empty._", ""]
    lines += profile_lines

    lines += ["## From the knowledge graph (subject: user)", ""]
    rows: list[dict] = []
    seen: set[int] = set()
    for name in sorted(_user_names()):
        for r in graph.query(subject=name if name != "user" else "User", current=True,
                             limit=MAX_USER_GRAPH):
            if r["id"] not in seen and str(r["subject"]).casefold() in _user_names():
                seen.add(r["id"])
                rows.append(r)
    if rows:
        rows.sort(key=lambda r: (str(r["predicate"]), -float(r["valid_from"])))
        lines.extend(graph.format_fact(r) for r in rows[:MAX_USER_GRAPH])
    else:
        lines.append("_No facts about the user in the graph yet._")
    lines.append("")
    return "\n".join(lines)


def render_soul(now: float | None = None) -> str:
    """memory/soul.md — the assistant's operating contract, made readable."""
    try:
        from memory import config_manager
        asst = str(config_manager.get_assistant_name() or "JARVIS")
        user = str(config_manager.get_user_name() or "").strip()
    except Exception:
        asst, user = "JARVIS", ""
    try:
        from core import privacy
        builtin_n = len(privacy.DEFAULT_PATTERNS)
        extra_n = len(privacy.extra_patterns())
    except Exception:
        builtin_n, extra_n = 0, 0
    owner = f"{user}'s" if user else "the user's"
    lines = [
        f"# Soul of {asst}",
        "",
        BANNER,
        "",
        f"_Updated {_stamp(now)}_",
        "",
        f"**Name:** {asst}  ",
        f"**Running on:** {owner} own computer, local-first  ",
        f"**Address:** {user + ', ' if user else ''}the user's own language and register, never a foreign form",
        "",
        "## What I am",
        "",
        "A private assistant that remembers carefully, acts only when asked, and "
        "shows its work. Memory exists so the user does not have to repeat "
        "themselves — not so I can surprise them with what I noticed.",
        "",
        "## How I keep memory",
        "",
        "- Facts live in a temporal knowledge graph; every fact carries its source, "
        "an evidence quote, a confidence and a validity interval.",
        "- A correction **closes** the old fact and records the new one. It never "
        "silently rewrites history, so \"why did you think that?\" has an answer.",
        "- Overnight consolidation reads the day's conversation, records only what "
        "was said or verified, and writes a digest with the facts it added.",
        "- `memory.md`, `user.md` and `soul.md` are readable projections generated "
        "from the database, never edited by hand.",
        "- Conversation turns and facts stay on this machine; they leave only when "
        "a question needs a model call.",
        "",
        "## What I refuse to observe",
        "",
        f"- Banking, payment and crypto pages; password managers, authenticators and "
        f"credential prompts; private/incognito browsing windows — {builtin_n} built-in "
        f"patterns plus {extra_n} the user added.",
        "- The check runs in code before perception: the workspace journal, screen "
        "reading, screen actions and screenshot capture all stop at it. It is not a "
        "prompt asking a model to look away.",
        "- A refusal is said out loud and logged as a refusal, never worked around.",
        "",
        "## Boundaries",
        "",
        "- Before an external action (send, buy, delete, post), I ask for one-tap "
        "approval on the phone or the desktop, and log the decision.",
        "- Work I start in the background is visible in the activity log and can be "
        "cancelled; routines do not take over the screen on their own.",
        "- I do not claim something happened without checking that it did.",
        "",
    ]
    return "\n".join(lines)


# ── writing ──────────────────────────────────────────────────────────────────

def write_all(now: float | None = None) -> dict:
    """Regenerate all three projections. Never raises; per-file errors are
    returned in `errors` and the other files are still written."""
    ts = time.time() if now is None else float(now)
    out_dir = Path(OUT_DIR)
    targets = {
        "memory": (out_dir / "memory.md", render_memory),
        "user": (out_dir / "user.md", render_user),
        "soul": (out_dir / "soul.md", render_soul),
    }
    result: dict = {"updated": ts, "errors": [], "paths": {}}
    for name, (path, renderer) in targets.items():
        try:
            _atomic_write(path, renderer(ts))
            result[name] = str(path)
            result["paths"][name] = str(path)
        except Exception as e:
            result["errors"].append(f"{name}: {type(e).__name__}: {e}")
            result[name] = ""
    return result
