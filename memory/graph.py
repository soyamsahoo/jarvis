"""memory/graph.py — a temporal knowledge graph that lives in one SQLite file.

WHY THIS EXISTS
    `long_term.json` holds profile facts as key -> value. That answers "what is
    the user's favourite food", but not "where did they live before", "when did
    we decide to drop the render service", or "who introduced us to X". Those
    are questions about entities and relationships that change over time, and a
    flat dictionary can only remember the latest answer — if it remembers at
    all.

    The graph stores facts as (subject, predicate, object) edges between
    entities. Every fact has a validity interval [valid_from, valid_to). A
    fact that is still true has no valid_to; when a newer fact contradicts an
    old one the old edge is CLOSED at that moment, never deleted. That is what
    makes "as of last Tuesday" and "why did you think that?" answerable from
    the same rows.

TEMPORAL, NOT JUST CURRENT
    Functional predicates (lives_in, favourite_color, status) supersede: a new
    object closes the previous open edge for that subject+predicate. Known
    multi-valued predicates (likes, knows, works_on, uses, owns, ...) are
    additive — liking tea does not make you stop liking coffee. `multi=True /
    False` overrides the guess when a caller knows better.

PROVENANCE
    Each fact carries where it came from (`source`: conversation, tool,
    correction, consolidation), an evidence quote, a confidence, and when it
    was recorded. Corrections keep the old fact visible in history instead of
    silently rewriting the row.

WHAT IS NOT HERE
    Raw conversation turns (that is memory/episodes.py) and the assistant's
    hand-maintained profile (that is long_term.json). Projections to readable
    Markdown live in memory/projection.py. The database stays on this machine.

THREADING
    One process-wide RLock around a short-lived connection per operation, WAL
    mode so a reader never blocks the writer, busy timeout of 10 seconds.
    Writes are rare (a consolidated batch or an explicit recall), so a single
    lock is simpler to prove correct than a pool and fast enough.
"""
from __future__ import annotations

import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

_BASE = Path(__file__).resolve().parent.parent
DB_PATH = _BASE / "memory" / "knowledge.db"

_LOCK = threading.RLock()
_WAL_READY: set[str] = set()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT    NOT NULL,
    norm    TEXT    NOT NULL UNIQUE,
    kind    TEXT    NOT NULL DEFAULT '',
    created REAL    NOT NULL,
    updated REAL    NOT NULL
);
CREATE TABLE IF NOT EXISTS facts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    subject_id    INTEGER NOT NULL,
    predicate     TEXT    NOT NULL,
    object_id     INTEGER,
    object_text   TEXT    NOT NULL DEFAULT '',
    valid_from    REAL    NOT NULL,
    valid_to      REAL,
    confidence    REAL    NOT NULL DEFAULT 0.8,
    source        TEXT    NOT NULL DEFAULT '',
    evidence      TEXT    NOT NULL DEFAULT '',
    recorded_at   REAL    NOT NULL,
    superseded_by INTEGER
);
CREATE INDEX IF NOT EXISTS facts_sp ON facts(subject_id, predicate);
CREATE INDEX IF NOT EXISTS facts_obj ON facts(object_id);
CREATE INDEX IF NOT EXISTS facts_open ON facts(valid_to);
CREATE INDEX IF NOT EXISTS facts_recorded ON facts(recorded_at);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

_SELECT = (
    "SELECT f.id, f.subject_id, s.name AS subject, f.predicate, f.object_id, "
    "       o.name AS object_entity, f.object_text, f.valid_from, f.valid_to, "
    "       f.confidence, f.source, f.evidence, f.recorded_at, f.superseded_by "
    "FROM facts f "
    "JOIN entities s ON s.id = f.subject_id "
    "LEFT JOIN entities o ON o.id = f.object_id "
)

# Predicates where several objects can be true at the same time. Anything not
# listed is treated as functional: a new value replaces the open old one.
MULTI_PREDICATES = frozenset({
    "likes", "dislikes", "loves", "hates", "knows", "works_on", "worked_on",
    "uses", "used", "owns", "owned", "has_pet", "interested_in", "member_of",
    "friend_of", "related_to", "speaks", "reads", "watches", "plays",
    "visits", "prefers", "wants", "needs", "enjoys", "follows",
})

_VALUE_HINTS = ("value", "literal", "text", "number", "date", "time", "quantity")
_ENTITY_STRIP = " \t\r\n.,;:!?\"'()[]{}<>"
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


# ── helpers ──────────────────────────────────────────────────────────────────

def _clean_label(text, limit: int = 160) -> str:
    return " ".join(str(text or "").split())[:limit].strip(_ENTITY_STRIP)


def _norm_entity(text) -> str:
    return _clean_label(text).casefold()


def _norm_predicate(text) -> str:
    raw = str(text or "").casefold()
    return re.sub(r"[^\w]+", "_", raw, flags=re.UNICODE).strip("_")[:60]


def _as_float(value, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _local_date(ts: float | None) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d")
    except (TypeError, ValueError, OSError):
        return ""


def _exists() -> bool:
    """True when the database file exists. Read paths check this first so a
    query never creates an empty database as a side effect (the prompt builder,
    SITREP and tests all read before anything has been consolidated)."""
    try:
        return Path(DB_PATH).exists()
    except OSError:
        return False


def _connect() -> sqlite3.Connection:
    path = Path(DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path), timeout=10)
    con.row_factory = sqlite3.Row
    key = str(path.resolve())
    if key not in _WAL_READY:
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            _WAL_READY.add(key)
        except sqlite3.Error:
            pass
    return con


def _ensure(con: sqlite3.Connection) -> None:
    con.executescript(_SCHEMA)


@contextmanager
def _db():
    with _LOCK:
        con = _connect()
        try:
            _ensure(con)
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()


def _row_dict(row: sqlite3.Row) -> dict:
    has_entity = row["object_id"] is not None
    return {
        "id": int(row["id"]),
        "subject": row["subject"],
        "predicate": row["predicate"],
        "object": row["object_entity"] if has_entity else row["object_text"],
        "object_type": "entity" if has_entity else "value",
        "valid_from": float(row["valid_from"]),
        "valid_to": (float(row["valid_to"]) if row["valid_to"] is not None else None),
        "current": row["valid_to"] is None,
        "confidence": float(row["confidence"]),
        "source": row["source"] or "",
        "evidence": row["evidence"] or "",
        "recorded_at": float(row["recorded_at"]),
        "superseded_by": row["superseded_by"],
    }


def _entity_id(con: sqlite3.Connection, name: str, now: float,
               kind: str = "") -> int:
    label = _clean_label(name)
    norm = label.casefold()
    if not norm:
        raise ValueError("an entity needs a name")
    row = con.execute("SELECT id FROM entities WHERE norm = ?", (norm,)).fetchone()
    if row is not None:
        if kind:
            con.execute(
                "UPDATE entities SET kind = ?, updated = ? "
                "WHERE id = ? AND kind = ''",
                (str(kind)[:40], now, row["id"]),
            )
        return int(row["id"])
    cur = con.execute(
        "INSERT INTO entities(name, norm, kind, created, updated) "
        "VALUES (?, ?, ?, ?, ?)",
        (label or norm, norm, str(kind or "")[:40], now, now),
    )
    return int(cur.lastrowid)


# ── writing ──────────────────────────────────────────────────────────────────

def remember(subject: str, predicate: str, obj: str, *,
             object_type: str = "entity",
             valid_from: float | None = None,
             confidence: float = 0.8,
             source: str = "conversation",
             evidence: str = "",
             multi: bool | None = None,
             recorded_at: float | None = None) -> dict:
    """Record one fact. Returns the stored row plus `created` and `closed`.

    `closed` lists the ids of open facts this one superseded (functional
    predicates only). Recording the exact same open fact again does not create
    a duplicate: it refreshes confidence/evidence and returns the existing row.

    Raises ValueError for a missing subject, predicate or object — callers
    (the consolidation loop, the knowledge tool) validate model output first.
    """
    subj_label = _clean_label(subject)
    pred = _norm_predicate(predicate)
    obj_label = _clean_label(obj)
    if not subj_label:
        raise ValueError("a fact needs a subject")
    if not pred:
        raise ValueError("a fact needs a predicate")
    if not obj_label:
        raise ValueError("a fact needs an object")

    otype = str(object_type or "entity").strip().lower()
    if otype in _VALUE_HINTS:
        otype = "value"
    if otype not in ("entity", "value"):
        otype = "entity"

    vf = _as_float(valid_from, time.time())
    ra = _as_float(recorded_at, time.time())
    conf = min(1.0, max(0.0, _as_float(confidence, 0.8)))
    ev = " ".join(str(evidence or "").split())[:600]
    src = " ".join(str(source or "conversation").split())[:40] or "conversation"
    additive = (pred in MULTI_PREDICATES) if multi is None else bool(multi)

    with _db() as con:
        sid = _entity_id(con, subj_label, ra)
        oid = (_entity_id(con, obj_label, ra, kind="value" if otype == "value" else "")
               if otype == "entity" else None)

        open_rows = con.execute(
            "SELECT id, object_id, object_text, valid_from, confidence, evidence "
            "FROM facts WHERE subject_id = ? AND predicate = ? AND valid_to IS NULL "
            "ORDER BY id",
            (sid, pred),
        ).fetchall()

        same = None
        for r in open_rows:
            if oid is not None:
                same_obj = (r["object_id"] == oid)
            else:
                same_obj = (r["object_id"] is None
                            and str(r["object_text"] or "").casefold()
                            == obj_label.casefold())
            if same_obj:
                same = r
                break

        if same is not None:
            if conf > float(same["confidence"]) or (ev and not same["evidence"]):
                con.execute(
                    "UPDATE facts SET confidence = MAX(confidence, ?), "
                    "evidence = CASE WHEN evidence = '' THEN ? ELSE evidence END "
                    "WHERE id = ?",
                    (conf, ev, same["id"]),
                )
            row = con.execute(_SELECT + " WHERE f.id = ?", (same["id"],)).fetchone()
            out = _row_dict(row)
            out.update({"created": False, "closed": []})
            return out

        closed: list[int] = []
        if not additive:
            for r in open_rows:
                end = max(vf, float(r["valid_from"]))
                con.execute(
                    "UPDATE facts SET valid_to = ?, superseded_by = NULL WHERE id = ?",
                    (end, r["id"]),
                )
                closed.append(int(r["id"]))

        cur = con.execute(
            "INSERT INTO facts(subject_id, predicate, object_id, object_text, "
            "valid_from, valid_to, confidence, source, evidence, recorded_at, "
            "superseded_by) VALUES (?, ?, ?, ?, ?, NULL, ?, ?, ?, ?, NULL)",
            (sid, pred, oid, "" if oid is not None else obj_label,
             vf, conf, src, ev, ra),
        )
        fid = int(cur.lastrowid)
        if closed:
            con.executemany(
                "UPDATE facts SET superseded_by = ? WHERE id = ?",
                [(fid, old_id) for old_id in closed],
            )
        row = con.execute(_SELECT + " WHERE f.id = ?", (fid,)).fetchone()
        out = _row_dict(row)
        out.update({"created": True, "closed": closed})
        return out


def retract(subject: str, predicate: str, obj: str | None = None, *,
            when: float | None = None) -> int:
    """Close the open fact(s) matching these coordinates without adding a new
    one: "that is no longer true". Returns how many were closed."""
    subj = _norm_entity(subject)
    pred = _norm_predicate(predicate)
    if not subj or not pred:
        raise ValueError("retract needs a subject and a predicate")
    at = _as_float(when, time.time())
    target = _clean_label(obj).casefold() if obj else ""
    with _db() as con:
        rows = con.execute(
            "SELECT f.id, f.object_id, f.object_text, o.norm AS onorm "
            "FROM facts f JOIN entities s ON s.id = f.subject_id "
            "LEFT JOIN entities o ON o.id = f.object_id "
            "WHERE s.norm = ? AND f.predicate = ? AND f.valid_to IS NULL",
            (subj, pred),
        ).fetchall()
        closed = 0
        for r in rows:
            if target:
                names = {str(r["onorm"] or "").casefold(),
                         str(r["object_text"] or "").casefold()}
                if target not in names:
                    continue
            con.execute(
                "UPDATE facts SET valid_to = ? WHERE id = ? "
                "AND (valid_to IS NULL OR valid_to > ?)",
                (at, r["id"], at),
            )
            closed += 1
        return closed


def forget(subject: str | None = None, predicate: str | None = None,
           obj: str | None = None, *, hard: bool = False,
           when: float | None = None) -> int:
    """Close (default) or permanently delete matching facts.

    At least one of subject / predicate / object is required — "forget
    everything" must be said on purpose, not through an empty filter.
    Returns the number of facts affected.
    """
    where: list[str] = []
    args: list = []
    subj = _norm_entity(subject) if subject else ""
    pred = _norm_predicate(predicate) if predicate else ""
    ob = _norm_entity(obj) if obj else ""
    if subj:
        where.append("s.norm = ?")
        args.append(subj)
    if pred:
        where.append("f.predicate = ?")
        args.append(pred)
    if ob:
        where.append("(o.norm = ? OR lower(f.object_text) = ?)")
        args.extend([ob, ob])
    if not where:
        raise ValueError("forget needs at least one of subject, predicate or object")

    sql_where = " AND ".join(where)
    at = _as_float(when, time.time())
    with _db() as con:
        ids = [int(r["id"]) for r in con.execute(
            "SELECT f.id FROM facts f JOIN entities s ON s.id = f.subject_id "
            "LEFT JOIN entities o ON o.id = f.object_id WHERE " + sql_where,
            args,
        ).fetchall()]
        if not ids:
            return 0
        marks = ",".join("?" for _ in ids)
        if hard:
            con.execute(f"DELETE FROM facts WHERE id IN ({marks})", ids)
            return len(ids)
        cur = con.execute(
            f"UPDATE facts SET valid_to = ? WHERE id IN ({marks}) "
            f"AND valid_to IS NULL", [at] + ids)
        return int(cur.rowcount or 0)


# ── reading ──────────────────────────────────────────────────────────────────

def query(subject: str | None = None, predicate: str | None = None,
          obj: str | None = None, *, as_of: float | None = None,
          current: bool = True, limit: int = 100,
          order: str = "valid") -> list[dict]:
    """Facts matching the filters. `as_of` asks what was true at that moment;
    otherwise `current=True` keeps only open facts and `current=False` returns
    history too."""
    where: list[str] = []
    args: list = []
    if subject:
        where.append("s.norm = ?")
        args.append(_norm_entity(subject))
    if predicate:
        where.append("f.predicate = ?")
        args.append(_norm_predicate(predicate))
    if obj:
        n = _norm_entity(obj)
        where.append("(o.norm = ? OR lower(f.object_text) = ?)")
        args.extend([n, n])
    if as_of is not None:
        ts = float(as_of)
        where.append("f.valid_from <= ? AND (f.valid_to IS NULL OR f.valid_to > ?)")
        args.extend([ts, ts])
    elif current:
        where.append("f.valid_to IS NULL")
    sql = _SELECT + (" WHERE " + " AND ".join(where) if where else "")
    sql += (" ORDER BY f.recorded_at DESC, f.id DESC" if order == "recorded"
            else " ORDER BY f.valid_from DESC, f.id DESC")
    sql += " LIMIT ?"
    args.append(max(1, min(500, int(limit or 100))))
    if not _exists():
        return []
    try:
        with _db() as con:
            return [_row_dict(r) for r in con.execute(sql, args).fetchall()]
    except Exception:
        return []


def about(entity: str, limit: int = 60) -> list[dict]:
    """Current facts where the entity is the subject or the object."""
    n = _norm_entity(entity)
    if not n:
        return []
    limit = max(1, min(500, int(limit or 60)))
    if not _exists():
        return []
    try:
        with _db() as con:
            rows = con.execute(
                _SELECT + " WHERE f.valid_to IS NULL AND (s.norm = ? OR o.norm = ?) "
                "ORDER BY f.valid_from DESC, f.id DESC LIMIT ?",
                (n, n, limit),
            ).fetchall()
            return [_row_dict(r) for r in rows]
    except Exception:
        return []


def timeline(entity: str, limit: int = 100) -> list[dict]:
    """Every fact touching the entity, oldest first, closed ones included."""
    n = _norm_entity(entity)
    if not n:
        return []
    limit = max(1, min(500, int(limit or 100)))
    if not _exists():
        return []
    try:
        with _db() as con:
            rows = con.execute(
                _SELECT + " WHERE s.norm = ? OR o.norm = ? "
                "ORDER BY f.valid_from ASC, f.id ASC LIMIT ?",
                (n, n, limit),
            ).fetchall()
            out = []
            for r in rows:
                d = _row_dict(r)
                d["side"] = "subject" if str(r["subject"]).casefold() == n else "object"
                out.append(d)
            return out
    except Exception:
        return []


def search(text: str, limit: int = 20, *, current_only: bool = True) -> list[dict]:
    """Every word in `text` must appear somewhere in the fact."""
    tokens = [t for t in _TOKEN_RE.findall(str(text or "").casefold()) if len(t) > 1][:8]
    if not tokens:
        return []
    where: list[str] = []
    args: list = []
    for tok in tokens:
        like = f"%{tok}%"
        where.append(
            "(lower(s.name) LIKE ? OR f.predicate LIKE ? "
            "OR lower(COALESCE(o.name, '')) LIKE ? OR lower(f.object_text) LIKE ? "
            "OR lower(f.evidence) LIKE ?)"
        )
        args.extend([like] * 5)
    if current_only:
        where.append("f.valid_to IS NULL")
    limit = max(1, min(100, int(limit or 20)))
    sql = _SELECT + " WHERE " + " AND ".join(where)
    sql += " ORDER BY f.recorded_at DESC, f.id DESC LIMIT ?"
    args.append(limit)
    if not _exists():
        return []
    try:
        with _db() as con:
            return [_row_dict(r) for r in con.execute(sql, args).fetchall()]
    except Exception:
        return []


def recent_facts(since_ts: float | None = None, limit: int = 10) -> list[dict]:
    """Current facts recorded since a moment, newest first."""
    limit = max(1, min(100, int(limit or 10)))
    since = _as_float(since_ts, 0.0)
    if not _exists():
        return []
    try:
        with _db() as con:
            rows = con.execute(
                _SELECT + " WHERE f.valid_to IS NULL AND f.recorded_at >= ? "
                "ORDER BY f.recorded_at DESC, f.id DESC LIMIT ?",
                (since, limit),
            ).fetchall()
            return [_row_dict(r) for r in rows]
    except Exception:
        return []


# ── meta (shared by consolidation) ───────────────────────────────────────────

def get_meta(key: str, default=None):
    if not _exists():
        return default
    try:
        with _db() as con:
            row = con.execute("SELECT value FROM meta WHERE key = ?", (str(key),)).fetchone()
            return row["value"] if row is not None else default
    except Exception:
        return default


def set_meta(key: str, value) -> None:
    with _db() as con:
        con.execute(
            "INSERT INTO meta(key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(key), str(value)),
        )


# ── presentation ─────────────────────────────────────────────────────────────

def format_fact(row: dict, *, include_status: bool = True) -> str:
    """One auditable line for a fact: subject · predicate → object + dates,
    confidence, source and evidence."""
    subj = row.get("subject") or ""
    pred = row.get("predicate") or ""
    obj = row.get("object") or ""
    bits: list[str] = []
    if row.get("current", True):
        bits.append(f"since {_local_date(row.get('valid_from'))}" if row.get("valid_from") else "")
    elif include_status:
        start = _local_date(row.get("valid_from"))
        end = _local_date(row.get("valid_to"))
        bits.append(f"{start} → {end}")
    try:
        bits.append(f"confidence {float(row.get('confidence', 0.8)):.2f}")
    except (TypeError, ValueError):
        pass
    if row.get("source"):
        bits.append(f"source: {row['source']}")
    line = f"- {subj} · {pred} → {obj}"
    meta = ", ".join(b for b in bits if b)
    if meta:
        line += f" ({meta})"
    evidence = " ".join(str(row.get("evidence") or "").split())
    if evidence:
        if len(evidence) > 140:
            evidence = evidence[:137] + "..."
        line += f' — "{evidence}"'
    return line


def format_for_prompt(limit_chars: int = 1400, max_facts: int = 40) -> str:
    """The compact block injected into the system prompt.

    Only current facts, grouped by subject, newest subjects first, bounded so
    a large graph never inflates every session's prompt.
    """
    rows = query(current=True, limit=max_facts, order="recorded")
    if not rows:
        return ""
    grouped: dict[str, list[str]] = {}
    for r in rows:
        parts = grouped.setdefault(r["subject"], [])
        item = f"{r['predicate']} = {r['object']}"
        if item not in parts:
            parts.append(item)
    lines = ["[KNOWLEDGE GRAPH — facts you recorded earlier with tools or overnight "
             "consolidation; closed/superseded facts are not shown. Use the knowledge "
             "tool to search, go back in time, or correct.]"]
    used = len(lines[0])
    truncated = False
    for subj, parts in grouped.items():
        line = f"- {subj}: " + "; ".join(parts)
        if used + len(line) + 1 > limit_chars:
            truncated = True
            break
        lines.append(line)
        used += len(line) + 1
    if len(lines) == 1:
        return ""
    if truncated:
        lines.append("(More facts are stored than fit here — use the knowledge tool to search them.)")
    return "\n".join(lines)


# ── introspection ────────────────────────────────────────────────────────────

def stats() -> dict:
    if not _exists():
        return {"entities": 0, "facts": 0, "current": 0, "with_evidence": 0,
                "oldest": 0.0, "newest": 0.0, "last_consolidated": "",
                "path": str(DB_PATH)}
    try:
        with _db() as con:
            entities = con.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
            facts = con.execute("SELECT COUNT(*) FROM facts").fetchone()[0]
            current = con.execute(
                "SELECT COUNT(*) FROM facts WHERE valid_to IS NULL").fetchone()[0]
            evidenced = con.execute(
                "SELECT COUNT(*) FROM facts WHERE evidence != ''").fetchone()[0]
            row = con.execute(
                "SELECT MIN(recorded_at), MAX(recorded_at) FROM facts").fetchone()
            meta = con.execute(
                "SELECT value FROM meta WHERE key = 'consolidate_last_run'").fetchone()
            return {
                "entities": int(entities), "facts": int(facts),
                "current": int(current), "with_evidence": int(evidenced),
                "oldest": float(row[0]) if row[0] is not None else 0.0,
                "newest": float(row[1]) if row[1] is not None else 0.0,
                "last_consolidated": meta["value"] if meta is not None else "",
                "path": str(DB_PATH),
            }
    except Exception as e:
        return {"entities": 0, "facts": 0, "current": 0, "with_evidence": 0,
                "oldest": 0.0, "newest": 0.0, "last_consolidated": "",
                "path": str(DB_PATH), "error": str(e)}
