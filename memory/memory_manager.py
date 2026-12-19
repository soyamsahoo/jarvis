import json
import os
import re
import time
from datetime import datetime
from threading import RLock
from pathlib import Path
import sys


def get_base_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


BASE_DIR         = get_base_dir()
MEMORY_PATH      = BASE_DIR / "memory" / "long_term.json"
# RLock, not Lock: update/forget take it and then call load/save, which take it
# again. The alternative is a helper that quietly forgets to lock, which is how
# two writers interleave and one fact disappears.
_lock            = RLock()
MAX_VALUE_LENGTH = 380

# Where a fact came from. "conversation" is what the user said, "tool" is
# something a tool established, "correction" is an explicit fix, and "legacy"
# is a fact written before this field existed. The UI shows these; the model
# sees them only when recall asks for provenance.
_SOURCES = {"conversation", "tool", "correction", "import", "legacy"}

# ── Why there are two very different numbers here ────────────────────────────
#
# There used to be one: MEMORY_MAX_CHARS = 2200, applied to the whole store. It
# was a *storage* limit, and it existed only because the entire memory was
# pasted into the system prompt on every connect — so growing the memory grew
# every single request. When it filled, _trim_to_limit() deleted the oldest
# entries and printed one line to a console nobody reads. A memory described as
# "deeply remembers projects, preferences and personal context" was in practice
# two pages long, and quietly forgot your sister's name after a few weeks.
#
# Storage and prompt budget are now separate concerns:
#
#   MEMORY_MAX_CHARS  — a runaway guard, not a feature limit. Nothing normal
#                       reaches it; a bug writing in a loop does.
#   PROMPT_CORE_CHARS — what actually rides in the system prompt every session.
#                       Smaller than the old whole-memory dump, so sessions
#                       start *faster* than before, not slower.
#
# Everything above the core stays on disk and is fetched on demand by the
# recall_memory tool — see search_memory() and format_memory_for_prompt().
MEMORY_MAX_CHARS  = 200_000
PROMPT_CORE_CHARS = 900
PROMPT_INDEX_CHARS = 420
# Most entries any one category may contribute to the core block, so a person
# with forty stored preferences still gets their sister into the prompt.
PROMPT_MAX_PER_CATEGORY = 6

def _empty_memory() -> dict:
    return {
        "identity":      {},
        "preferences":   {},
        "projects":      {},
        "relationships": {},
        "wishes":        {},
        "notes":         {},
    }

def load_memory() -> dict:
    if not MEMORY_PATH.exists():
        return _empty_memory()
    with _lock:
        try:
            data = json.loads(MEMORY_PATH.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                base = _empty_memory()
                for key in base:
                    if key not in data:
                        data[key] = {}
                return data
            return _empty_memory()
        except Exception as e:
            print(f"[Memory] ⚠️ Load error: {e}")
            return _empty_memory()

def _all_entries(memory: dict) -> list[tuple]:
    entries = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            if isinstance(entry, dict) and "value" in entry:
                entries.append((cat, key, entry))
    return entries


# Set by main.py so a trim can reach the activity log. Deleting something a
# person told you and mentioning it only on stdout is how a memory loses trust.
_trim_notifier = None


def set_trim_notifier(fn) -> None:
    """Register a callable(str) that surfaces trims to the user."""
    global _trim_notifier
    _trim_notifier = fn


def _trim_to_limit(memory: dict) -> dict:
    if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
        return memory
    entries = _all_entries(memory)
    entries.sort(key=lambda t: t[2].get("updated", "0000-00-00"))
    dropped = []
    for cat, key, _ in entries:
        if len(json.dumps(memory, ensure_ascii=False)) <= MEMORY_MAX_CHARS:
            break
        del memory[cat][key]
        dropped.append(f"{cat}/{key}")
        print(f"[Memory] 🗑️  Trimmed {cat}/{key}")
    if dropped and _trim_notifier:
        try:
            _trim_notifier(
                f"SYS: Memory full — forgot {len(dropped)} oldest entries "
                f"({', '.join(dropped[:3])}{'…' if len(dropped) > 3 else ''})"
            )
        except Exception:
            pass
    return memory

def save_memory(memory: dict) -> None:
    """Write atomically: a power cut leaves the old file, never half of a new one."""
    if not isinstance(memory, dict):
        return
    memory = _trim_to_limit(memory)
    MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _lock:
        tmp = MEMORY_PATH.with_name(MEMORY_PATH.name + ".tmp")
        tmp.write_text(json.dumps(memory, indent=2, ensure_ascii=False),
                       encoding="utf-8")
        for attempt in range(20):
            try:
                os.replace(tmp, MEMORY_PATH)
                return
            except PermissionError:
                # Windows: a reader or an antivirus scan can hold the file for
                # a moment. Worth a short wait; a lost fact is not.
                if attempt == 19:
                    raise
                time.sleep(0.05)


def _truncate_value(val: str) -> str:
    if isinstance(val, str) and len(val) > MAX_VALUE_LENGTH:
        return val[:MAX_VALUE_LENGTH].rstrip() + "…"
    return val


def _today() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def _now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _norm_source(source: str) -> str:
    s = str(source or "").strip().lower()
    return s if s in _SOURCES else "conversation"


def _norm_confidence(value) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return 1.0
    return max(0.0, min(1.0, f))


def _existing_entry(raw) -> dict | None:
    """Read a fact written by any version of this file.

    Old versions stored a bare string, then a dict with value/updated only.
    Both are still read; neither is rewritten just because this version loaded
    it, because a read should not touch the user's disk."""
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        return {"value": raw}
    return None


def _recursive_update(target: dict, updates: dict, source: str = "conversation",
                      confidence: float = 1.0, reason: str = "") -> bool:
    changed = False
    for key, value in updates.items():
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        if isinstance(value, dict) and "value" not in value:
            if key not in target or not isinstance(target[key], dict):
                target[key] = {}
                changed = True
            if _recursive_update(target[key], value, source, confidence, reason):
                changed = True
        else:
            new_val = _truncate_value(str(value["value"] if isinstance(value, dict) else value))
            raw = target.get(key)
            existing = _existing_entry(raw)

            if existing is not None and existing.get("value") == new_val:
                # The value is unchanged. Backfill provenance on an entry from
                # an older version, but never rewrite a date just because it was
                # mentioned again.
                if not isinstance(raw, dict):
                    # A bare string from an old file: replace it with the dict
                    # shape so the backfilled metadata is actually stored.
                    target[key] = existing
                    changed = True
                if "source" not in existing:
                    existing["source"] = _norm_source(source)
                    changed = True
                if "confidence" not in existing:
                    existing["confidence"] = _norm_confidence(confidence)
                    changed = True
                continue

            entry: dict = {
                "value":      new_val,
                "updated":    _today(),
                "created":    (existing or {}).get("created")
                              or (existing or {}).get("updated")
                              or _now_iso(),
                "source":     _norm_source(source),
                "confidence": _norm_confidence(confidence),
            }
            if existing is not None:
                history = [h for h in (existing.get("history") or [])
                           if isinstance(h, dict)]
                previous = {
                    "value":      existing.get("value", ""),
                    "updated":    existing.get("updated", ""),
                    "source":     existing.get("source", "legacy"),
                    "confidence": existing.get("confidence", 1.0),
                    "at":         _now_iso(),
                }
                if reason:
                    previous["reason"] = str(reason)[:200]
                entry["history"] = (history + [previous])[-3:]
            if reason:
                entry["reason"] = str(reason)[:200]
            target[key] = entry
            changed = True
    return changed


def update_memory(memory_update: dict, source: str = "conversation",
                  confidence: float = 1.0, reason: str = "") -> dict:
    if not isinstance(memory_update, dict) or not memory_update:
        return load_memory()
    with _lock:
        memory = load_memory()
        if _recursive_update(memory, memory_update, source, confidence, reason):
            save_memory(memory)
            print(f"[Memory] 💾 Saved: {list(memory_update.keys())} ({_norm_source(source)})")
        return memory

def _entry_value(entry) -> str:
    """Accept both the {'value': ..., 'updated': ...} shape and a bare string,
    because early versions of the store wrote plain strings."""
    if isinstance(entry, dict):
        return str(entry.get("value", "") or "").strip()
    return str(entry or "").strip()


def _pretty(key: str) -> str:
    return key.replace("_", " ").strip()


# Identity is always in the prompt; these categories compete for the remaining
# budget by recency.
_CATEGORY_LABELS = {
    "preferences":   "Preferences",
    "projects":      "Active projects / goals",
    "relationships": "People in their life",
    "wishes":        "Wishes / plans",
    "notes":         "Notes",
}

_IDENTITY_FIELDS = ["name", "age", "birthday", "city", "job",
                    "language", "school", "nationality"]


def format_memory_for_prompt(memory: dict | None) -> str:
    """Build the memory block that goes into the system prompt.

    This used to dump everything. It now sends three things:

      1. IDENTITY  - always, in full. It is small, and it is wrong for the
         assistant to have to look up your name.
      2. RECENT    - the most recently updated entries from every other
         category, up to PROMPT_CORE_CHARS. Recency is the cheapest useful
         relevance signal available without embeddings.
      3. AN INDEX  - the *keys* of everything else, values omitted.

    Point 3 is what makes recall work at all. A model cannot decide to look
    something up if it does not know the thing exists: with only points 1 and 2,
    "who is Ayse?" would get "I don't know" while ayse_sister sat on disk
    unread. The index costs a few hundred characters and turns recall from a
    gamble into a lookup.

    Net effect on latency: this block is SMALLER than the old full dump, so
    every session connects with fewer tokens. Occasionally the model spends one
    extra round trip on recall_memory - covered by the acknowledgment it
    already speaks before any slow step."""
    if not memory:
        return ""

    core_lines: list[str] = []

    # 1. Identity - always, in full
    identity = memory.get("identity", {}) or {}
    for field in _IDENTITY_FIELDS:
        val = _entry_value(identity.get(field))
        if not val:
            continue
        if field == "language":
            # Labelled as an observation, not a setting. A bare "Language:
            # English" line written months ago reads like a standing order and
            # was one of the reasons a Turkish question came back in English.
            core_lines.append(
                f"Has spoken to you in: {val} (an observation about the past — "
                f"always answer in the language of their CURRENT message)")
        else:
            core_lines.append(f"{field.title()}: {val}")
    for key, entry in identity.items():
        if key in _IDENTITY_FIELDS:
            continue
        val = _entry_value(entry)
        if val:
            core_lines.append(f"{_pretty(key).title()}: {val}")

    # 2. Everything else, most recently updated first
    rest: list[tuple[str, str, str, str]] = []   # (updated, cat, key, value)
    for cat in _CATEGORY_LABELS:
        for key, entry in (memory.get(cat, {}) or {}).items():
            val = _entry_value(entry)
            if not val:
                continue
            updated = (entry.get("updated", "") if isinstance(entry, dict) else "") or "0000-00-00"
            rest.append((updated, cat, key, val))
    rest.sort(key=lambda t: t[0], reverse=True)

    used    = sum(len(l) + 1 for l in core_lines)
    shown: dict[str, list[str]] = {}
    overflow: dict[str, list[str]] = {}

    # Recency decides order, but no single category may take the whole budget.
    # Without the cap, someone with forty stored preferences gets a prompt that
    # is forty preferences and not one person's name — the categories that
    # matter most in conversation are also the ones that change least often, so
    # pure recency systematically buries them.
    per_cat_used: dict[str, int] = {}
    for _updated, cat, key, val in rest:
        line = f"  - {_pretty(key).title()}: {val}"
        if (per_cat_used.get(cat, 0) < PROMPT_MAX_PER_CATEGORY
                and used + len(line) + 1 <= PROMPT_CORE_CHARS):
            shown.setdefault(cat, []).append(line)
            per_cat_used[cat] = per_cat_used.get(cat, 0) + 1
            used += len(line) + 1
        else:
            overflow.setdefault(cat, []).append(_pretty(key))

    # The index is a table of contents, so it is interleaved across categories
    # rather than continuing in recency order. Sorted by recency it would list
    # twenty-four preferences before the first relationship, and the one entry
    # the index exists for — the old fact the model has no other way to know
    # about — would fall off the end.
    indexed: list[str] = []
    if overflow:
        cats  = [c for c in _CATEGORY_LABELS if overflow.get(c)]
        cursor = {c: 0 for c in cats}
        while cats:
            for cat in list(cats):
                i = cursor[cat]
                if i >= len(overflow[cat]):
                    cats.remove(cat)
                    continue
                indexed.append(overflow[cat][i])
                cursor[cat] = i + 1

    for cat, label in _CATEGORY_LABELS.items():
        if shown.get(cat):
            core_lines.append("")
            core_lines.append(f"{label}:")
            core_lines.extend(shown[cat])

    if not core_lines and not indexed:
        return ""

    out = [
        "[WHAT YOU KNOW ABOUT THIS PERSON — use naturally, never recite like a list]",
        *core_lines,
    ]

    # 3. The index of what is on disk but not in this prompt
    if indexed:
        budget, names = PROMPT_INDEX_CHARS, []
        for n in indexed:
            if budget - len(n) - 2 < 0:
                break
            names.append(n)
            budget -= len(n) + 2
        if names:
            out.append("")
            out.append(
                "[ALSO REMEMBERED — values not shown here. Call recall_memory "
                "with a keyword to read any of these before saying you do not know]"
            )
            out.append(", ".join(names)
                       + (f" (+{len(indexed) - len(names)} more)"
                          if len(indexed) > len(names) else ""))

    return "\n".join(out) + "\n"


# ── Recall ────────────────────────────────────────────────────────────────────

def _score(query_words: list[str], cat: str, key: str, value: str) -> int:
    """Cheap lexical relevance. No embeddings, no network, no model call - this
    runs in well under a millisecond, which is the entire point: recall must
    cost one model round trip, never two."""
    hay_key = _pretty(key).lower()
    hay_val = value.lower()
    score   = 0
    for w in query_words:
        if not w:
            continue
        if w == hay_key:
            score += 10
        elif w in hay_key:
            score += 6
        if w in hay_val:
            score += 3
        if w in cat:
            score += 1
    return score


def search_memory(query: str, limit: int = 8) -> str:
    """Find stored facts matching `query`. Backs the recall_memory tool.

    An empty query is treated as "show me everything you know", capped - the
    model asks that when the user says "what do you remember about me?"."""
    memory = load_memory()
    words  = [w for w in re.split(r"[^\w]+", (query or "").lower()) if len(w) > 1]

    rows: list[tuple[int, str, str, str, dict]] = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue                     # skip 'sessions', which is a list
        for key, entry in items.items():
            val = _entry_value(entry)
            if not val:
                continue
            s = _score(words, cat, key, val) if words else 1
            if s > 0:
                meta = entry if isinstance(entry, dict) else {}
                rows.append((s, cat, key, val, meta))

    if not rows:
        return (f"Nothing stored about '{query}'." if query
                else "I have not stored anything about this person yet.")

    rows.sort(key=lambda r: (-r[0], r[2]))
    lines = []
    for _s, cat, key, val, meta in rows[:max(1, limit)]:
        source = meta.get("source") or "legacy"
        updated = meta.get("updated") or ""
        # Provenance rides with the fact so the model can say when it learned
        # something instead of presenting every memory as timeless truth.
        stamp = f" [{source}{', ' + updated if updated else ''}]" if source != "legacy" else ""
        lines.append(f"{cat}/{_pretty(key)}: {val}{stamp}")
    head  = (f"Stored facts matching '{query}':" if query
             else "Everything currently stored:")
    more  = (f"\n(+{len(rows) - len(lines)} more — search with a narrower keyword)"
             if len(rows) > len(lines) else "")
    return head + "\n" + "\n".join(lines) + more


def all_entries_for_ui() -> list[dict]:
    """Flat list for the memory panel: what JARVIS knows, where it came from,
    and when it last changed. Sorted newest first so the panel opens on what
    changed most recently."""
    memory = load_memory()
    rows = []
    for cat, items in memory.items():
        if not isinstance(items, dict):
            continue
        for key, entry in items.items():
            val = _entry_value(entry)
            if not val:
                continue
            meta = entry if isinstance(entry, dict) else {}
            try:
                confidence = max(0.0, min(1.0, float(meta.get("confidence", 1.0))))
            except (TypeError, ValueError):
                confidence = 1.0
            rows.append({
                "category":   cat,
                "key":        key,
                "value":      val,
                "updated":    meta.get("updated", "") or "",
                "created":    meta.get("created") or meta.get("updated") or "",
                "source":     meta.get("source") or "legacy",
                "confidence": confidence,
                "history":    len(meta.get("history") or []),
            })
    rows.sort(key=lambda r: (r["updated"] or r["created"] or "0000-00-00"), reverse=True)
    return rows


def remember(key: str, value: str, category: str = "notes",
             source: str = "conversation", confidence: float = 1.0) -> str:
    valid = {"identity", "preferences", "projects", "relationships", "wishes", "notes"}
    if category not in valid:
        category = "notes"
    update_memory({category: {key: {"value": value}}},
                  source=source, confidence=confidence)
    return f"Remembered: {category}/{key} = {value}"


def correct(key: str, value: str, category: str = "notes", reason: str = "") -> str:
    """Replace a fact and keep the previous value in its history.

    This is the difference between a memory that can be fixed and a memory that
    has to be deleted. The old value stays available for explanation, bounded to
    the last three changes so a frequently edited fact cannot grow forever."""
    valid = {"identity", "preferences", "projects", "relationships", "wishes", "notes"}
    if category not in valid:
        category = "notes"
    key = str(key or "").strip()
    value = str(value or "").strip()
    if not key or not value:
        return "A correction needs both a key and a value."

    memory = load_memory()
    existing = _existing_entry((memory.get(category) or {}).get(key))
    old_value = _entry_value(existing) if existing else ""
    if existing is None:
        update_memory({category: {key: {"value": value}}},
                      source="correction", confidence=1.0, reason=reason)
        return f"Stored: {category}/{key} = {value} (there was nothing to correct)."
    if old_value == value:
        return f"No change: {category}/{key} already says that."

    update_memory({category: {key: {"value": value}}},
                  source="correction", confidence=1.0, reason=reason)
    return f"Corrected {category}/{key}: '{old_value}' -> '{value}'."


def forget(key: str, category: str = "notes") -> str:
    with _lock:
        memory = load_memory()
        cat    = memory.get(category, {})
        if key in cat:
            del cat[key]
            memory[category] = cat
            save_memory(memory)
            return f"Forgotten: {category}/{key}"
        return f"Not found: {category}/{key}"


forget_memory = forget


def explain_memory(key: str, category: str = "") -> str:
    """Where a fact came from: source, dates, confidence, previous values.

    Backs the memory_manage 'why' action, so "why do you think that?" has an
    answer that is not improvised."""
    needle = str(key or "").strip().lower()
    wanted_cat = str(category or "").strip().lower()
    if not needle:
        return "Tell me which fact you want explained."

    matches: list[tuple[str, str, dict]] = []
    for cat, items in load_memory().items():
        if not isinstance(items, dict):
            continue
        if wanted_cat and cat.lower() != wanted_cat:
            continue
        for k, raw in items.items():
            entry = _existing_entry(raw) or {}
            hay = f"{k} {_entry_value(entry)}".lower()
            if needle in hay:
                matches.append((cat, k, entry))
        if len(matches) >= 8:
            break

    if not matches:
        return f"Nothing stored matches '{key}'."

    lines = []
    for cat, k, entry in matches[:5]:
        value = _entry_value(entry)
        source = entry.get("source") or "legacy"
        confidence = _norm_confidence(entry.get("confidence", 1.0))
        created = entry.get("created") or entry.get("updated") or "unknown"
        updated = entry.get("updated") or "unknown"
        lines.append(
            f"{cat}/{k}: {value} — source {source}, learned {created}, "
            f"updated {updated}, confidence {int(confidence * 100)}%"
        )
        if entry.get("reason"):
            lines.append(f"  note: {entry['reason']}")
        history = entry.get("history") or []
        if history:
            previous = history[-1]
            if isinstance(previous, dict):
                lines.append(
                    f"  before: {previous.get('value', '')} "
                    f"(changed {previous.get('at', 'unknown')})"
                )
    return "\n".join(lines)


# ── Session memory ─────────────────────────────────────────────────────────────

_SESSION_MAX = 3   # safety cap — in practice 0-1 entries after pop


def save_session_summary(summary: str, language: str = "") -> None:
    """Append a 1-2 sentence session summary to long_term.json['sessions']."""
    summary = (summary or "").strip()
    if not summary:
        return
    with _lock:
        memory   = load_memory()
        sessions = memory.get("sessions", [])
        if not isinstance(sessions, list):
            sessions = []
        entry: dict = {
            "date":    datetime.now().strftime("%Y-%m-%d"),
            "summary": summary[:280],
        }
        if language:
            entry["language"] = language
        sessions.append(entry)
        memory["sessions"] = sessions[-_SESSION_MAX:]
        save_memory(memory)
    print(f"[Memory] 📝 Session saved ({entry['date']}): {summary[:60]}…")


def pop_last_session() -> dict | None:
    """
    Return AND remove the most recent session entry.
    Calling this consumes the entry so it is never repeated in future briefings.
    """
    with _lock:
        try:
            memory   = load_memory()
            sessions = memory.get("sessions", [])
            if not isinstance(sessions, list) or not sessions:
                return None
            entry = sessions.pop()          # remove the last entry
            memory["sessions"] = sessions
            save_memory(memory)
            return entry
        except Exception as e:
            print(f"[Memory] ⚠️ pop_last_session error: {e}")
            return None