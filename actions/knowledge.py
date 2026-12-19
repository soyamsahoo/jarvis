"""actions/knowledge.py — the model-facing door to the temporal knowledge graph.

The graph is only useful if the assistant both reads it before answering and
writes to it when the user says something durable. This action exposes:
search / about / remember / correct / forget / timeline / stats, plus a
manual `consolidate` that lets the user say "consolidate what we talked about".

Every write regenerates memory.md / user.md / soul.md (best effort) so the
human-auditable views never lag behind what the assistant knows.
"""
from __future__ import annotations

import threading
from datetime import datetime

from core import outcome
from memory import graph, projection


def _limit(value, default: int = 12, high: int = 50) -> int:
    try:
        n = int(float(value))
    except (TypeError, ValueError):
        return default
    return max(1, min(high, n))


def _date(ts) -> str:
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return "?"


def _refresh_projections() -> None:
    try:
        result = projection.write_all()
        errors = result.get("errors") or []
        if errors:
            print(f"[Knowledge] projection: {'; '.join(errors)}")
    except Exception as e:
        print(f"[Knowledge] projection failed: {e}")


def knowledge(parameters: dict, player=None) -> str:
    """Query or update the long-term knowledge graph. Never raises."""
    try:
        p = parameters if isinstance(parameters, dict) else {}
        action = str(p.get("action") or "search").strip().lower()
        subject = " ".join(str(p.get("subject") or "").split())
        predicate = " ".join(str(p.get("predicate") or "").split())
        obj = " ".join(str(p.get("object") or "").split())
        query = " ".join(str(p.get("query") or "").split())
        limit = _limit(p.get("limit"), 12, 50)

        if action in ("search", "recall", "find", "list"):
            if query:
                rows = graph.search(query, limit=limit)
                header = f"{len(rows)} fact(s) matching {query!r}:"
            elif subject or predicate or obj:
                rows = graph.query(subject=subject or None, predicate=predicate or None,
                                   obj=obj or None, limit=limit)
                header = f"{len(rows)} current fact(s):"
            else:
                rows = graph.query(current=True, limit=limit, order="recorded")
                header = f"{len(rows)} most recent current fact(s):"
            if not rows:
                return "Nothing in the knowledge graph matches that."
            return header + "\n" + "\n".join(graph.format_fact(r) for r in rows)

        if action in ("about", "entity"):
            entity = subject or query
            if not entity:
                return "Tell me which person, project or thing to look up."
            rows = graph.about(entity, limit=limit)
            if not rows:
                return (f"I have no current facts about '{entity}'. If the user "
                        f"told you one, record it with action=remember.")
            return f"Current facts about {entity}:\n" + "\n".join(
                graph.format_fact(r) for r in rows)

        if action == "remember":
            if not (subject and predicate and obj):
                return "A fact needs a subject, a predicate and an object."
            row = graph.remember(
                subject, predicate, obj,
                object_type="value" if p.get("literal") else "entity",
                confidence=p.get("confidence", 0.85),
                source="conversation",
                evidence=str(p.get("evidence") or "").strip(),
            )
            _refresh_projections()
            note = ""
            if row.get("closed"):
                n = len(row["closed"])
                note = f" (closed {n} earlier value{'s' if n != 1 else ''})"
            elif not row.get("created"):
                note = " (already known)"
            return (f"Noted in the knowledge graph: {row['subject']} · "
                    f"{row['predicate']} → {row['object']}{note}.")

        if action == "correct":
            if not (subject and predicate):
                return ("A correction needs the subject and the predicate; put "
                        "the new value in object, or leave object empty to mark "
                        "the old fact as no longer true.")
            before = graph.query(subject=subject, predicate=predicate,
                                 current=True, limit=10)
            old_text = " / ".join(str(r.get("object")) for r in before)
            if obj:
                otype = ("value" if p.get("literal") else
                         (before[0]["object_type"] if before else "entity"))
                row = graph.remember(
                    subject, predicate, obj, object_type=otype,
                    confidence=0.95, source="correction",
                    evidence=str(p.get("evidence") or "").strip() or "user correction",
                )
                msg = (f"Corrected: {subject} · {predicate} is now {row['object']}.")
                if old_text and old_text != str(row["object"]):
                    msg += f" (was {old_text})"
            else:
                closed = graph.retract(subject, predicate)
                msg = (f"Marked {subject} · {predicate} as no longer true."
                       if closed else
                       f"I had no current {subject} · {predicate} fact to retract.")
            _refresh_projections()
            return msg

        if action == "forget":
            if not (subject or predicate or obj):
                return "Tell me which subject, predicate or object to forget."
            hard = bool(p.get("hard"))
            count = graph.forget(subject=subject or None, predicate=predicate or None,
                                 obj=obj or None, hard=hard)
            if not count:
                return "Nothing matched, so nothing was forgotten."
            _refresh_projections()
            return (f"Forgot {count} fact{'s' if count != 1 else ''} "
                    + ("permanently." if hard else
                       "(closed as no longer true; history is kept)."))

        if action == "timeline":
            entity = subject or query
            if not entity:
                return "Tell me which entity's timeline to show."
            rows = graph.timeline(entity, limit=limit)
            if not rows:
                return f"I have no timeline facts for '{entity}'."
            lines = [f"Timeline for {entity}:"]
            for r in rows:
                start = _date(r["valid_from"])
                end = _date(r["valid_to"]) if r.get("valid_to") else "now"
                flag = "" if r.get("current") else " [ended]"
                lines.append(f"- {start} → {end}: {r['subject']} · {r['predicate']} → "
                             f"{r['object']}{flag} ({r.get('source') or 'unknown'})")
            return "\n".join(lines)

        if action == "stats":
            st = graph.stats()
            if st.get("error"):
                return f"The knowledge graph could not be read: {st['error']}"
            last = st.get("last_consolidated") or ""
            try:
                last = (datetime.fromtimestamp(float(last)).strftime("%Y-%m-%d %H:%M")
                        if last else "never")
            except (TypeError, ValueError, OSError):
                last = str(last) or "never"
            return (f"Knowledge graph: {st.get('current', 0)} current facts across "
                    f"{st.get('entities', 0)} entities ({st.get('facts', 0)} total "
                    f"including history; {st.get('with_evidence', 0)} with evidence). "
                    f"Last consolidation: {last}.")

        if action == "consolidate":
            try:
                from memory import consolidate as consolidate_mod

                def _work():
                    try:
                        res = consolidate_mod.run()
                        print(f"[Consolidate] manual run: ok={res.get('ok')} "
                              f"turns={res.get('turns')} facts={res.get('facts')} "
                              f"errors={res.get('errors')}")
                    except Exception as e:
                        print(f"[Consolidate] manual run failed: {e}")

                threading.Thread(target=_work, daemon=True,
                                 name="consolidate-manual").start()
            except Exception as e:
                return outcome.failed("consolidate", f"could not start: {e}")
            return ("Started consolidating recent conversation into the knowledge "
                    "graph in the background; the result will be logged.")

        return ("Unknown knowledge action. Use one of: search, about, remember, "
                "correct, forget, timeline, stats, consolidate.")
    except Exception as e:
        return outcome.failed("knowledge", f"the knowledge graph could not be used: {e}")


TOOL = {
    "name": "knowledge",
    "description": (
        "Read and update the long-term temporal knowledge graph: facts about "
        "people, projects, preferences and decisions, each with a date range, "
        "source and evidence. Use action=search before saying you do not know "
        "something about the user's people or projects; action=about for "
        "everything current on one entity; action=timeline to see what used to "
        "be true and when it changed; action=remember when the user states a "
        "durable fact (subject, predicate, object - e.g. User / works_on / "
        "Project Atlas, or a person's role); action=correct when the user says "
        "a remembered fact is wrong or has changed (include the new object, or "
        "leave object empty to mark it no longer true); action=forget when the "
        "user asks to erase a fact; action=stats for counts; action=consolidate "
        "to process recent conversation now. Do not store guesses, small talk "
        "or the assistant's own plans; profile facts with simple keys still go "
        "to save_memory as before."
    ),
    "brief": (
        "Temporal knowledge graph: search/about/timeline facts with provenance; "
        "remember, correct, forget, stats, consolidate."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": ("search, about, remember, correct, forget, "
                                "timeline, stats, or consolidate."),
                "enum": ["search", "about", "remember", "correct", "forget",
                         "timeline", "stats", "consolidate"],
            },
            "subject": {
                "type": "STRING",
                "description": ("The entity the fact is about. Use 'User' for facts "
                                "about the user themselves. Required for remember/"
                                "correct; one option for search/about/timeline/forget."),
            },
            "predicate": {
                "type": "STRING",
                "description": ("Short snake_case relation, e.g. lives_in, "
                                "works_on, favorite_color, deadline, likes."),
            },
            "object": {
                "type": "STRING",
                "description": ("For remember/correct: the value or the other "
                                "entity. Leave empty for a correction that only "
                                "marks the old fact no longer true."),
            },
            "literal": {
                "type": "BOOLEAN",
                "description": ("True when object is a date, number or short "
                                "description rather than a named entity."),
            },
            "query": {
                "type": "STRING",
                "description": ("Free text for search; or the entity name for "
                                "about/timeline when subject is omitted."),
            },
            "evidence": {
                "type": "STRING",
                "description": "Short quote or reason supporting the fact (optional).",
            },
            "confidence": {
                "type": "NUMBER",
                "description": "0.0-1.0, optional; defaults to 0.85 for a stated fact.",
            },
            "hard": {
                "type": "BOOLEAN",
                "description": ("For forget: true deletes the rows permanently; "
                                "false (default) closes them as no longer true."),
            },
            "limit": {
                "type": "INTEGER",
                "description": "Maximum facts to return, 1-50 (default 12).",
            },
        },
        "required": ["action"],
    },
    "handler": knowledge,
}
