"""core/sitrep.py — one source of truth for "what is going on right now?".

WHY THIS EXISTS
    The HUD had a dozen separate panels, each reading its own engine on its own
    timer, and no single answer to the question a person actually asks: "give
    me a sitrep." The full-screen SITREP overlay, the boot sequence, the
    `show_sitrep` tool and the tests all need the same facts, so they all read
    them from here.

    Nothing in this module imports Qt. It is pure standard library plus psutil,
    which means it can be tested without a display and called from a worker
    thread without touching a widget.

WHAT IT COLLECTS
    identity   engine, voice, assistant name, user name
    now        foreground app and title + idle state (core/awareness cache)
    system     CPU, memory, uptime, process count
    watches    armed and stored watches (core/watches)
    tasks      active/recent background tasks (core/tasks)
    routines   scheduled and idle routines (core/routines)
    activity   the last few recorded actions (core/audit)
    memory     stored fact count and newest facts (memory/memory_manager)
    episodes   recorded conversation turn count (memory/episodes)

    Every section is collected behind its own guard. One unreadable store makes
    that section empty and records an error string; it never takes the report
    down with it.
"""
from __future__ import annotations

import time
from datetime import datetime

_ACTIVE_TASK_STATUSES = ("queued", "scheduled", "running", "waiting_quota")
_FINISHED_TASK_STATUSES = ("done", "failed", "cancelled")


# ── small helpers ────────────────────────────────────────────────────────────

def greeting(hour: int | None = None) -> str:
    """A greeting for a 24-hour clock hour (local time when omitted)."""
    try:
        h = int(time.localtime().tm_hour if hour is None else hour) % 24
    except Exception:
        h = 12
    if 5 <= h < 12:
        return "Good morning"
    if 12 <= h < 18:
        return "Good afternoon"
    return "Good evening"


def format_uptime(seconds) -> str:
    """Compact human uptime: `<1m`, `12m`, `4h 05m`, `2d 03h`."""
    if seconds is None:
        return "--"
    try:
        sec = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "--"
    if sec < 60:
        return "<1m"
    minutes = int(sec // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h {minutes:02d}m"
    days, hours = divmod(hours, 24)
    return f"{days}d {hours:02d}h"


def _plural(n, one: str, many: str | None = None) -> str:
    return one if int(n) == 1 else (many if many is not None else one + "s")


def _int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


# ── section collectors ───────────────────────────────────────────────────────
# Each returns fresh plain data (no engine objects), so callers can hold a
# snapshot while engines keep mutating behind them.

def _empty_identity() -> dict:
    return {"engine": "GEMINI LIVE", "voice": "--", "assistant_name": "JARVIS",
            "user_name": "", "mode": "gemini", "brief": False}


def _collect_identity() -> dict:
    from memory import config_manager as cfg
    try:
        mode = str(cfg.get_provider_mode() or "gemini").strip().lower()
    except Exception:
        mode = "gemini"
    engine = "GEMINI LIVE" if mode == "gemini" else f"LOCAL {mode.upper()}"
    try:
        voice = str(cfg.get_voice() or "--").upper()
    except Exception:
        voice = "--"
    try:
        assistant = str(cfg.get_assistant_name() or "JARVIS").strip() or "JARVIS"
    except Exception:
        assistant = "JARVIS"
    try:
        user = str(cfg.get_user_name() or "").strip()
    except Exception:
        user = ""
    try:
        brief = bool(cfg.get_brief_enabled())
    except Exception:
        brief = False
    return {"engine": engine, "voice": voice, "assistant_name": assistant,
            "user_name": user, "mode": mode, "brief": brief}


def _empty_now() -> dict:
    return {"available": False, "foreground": False, "app": "", "app_raw": "",
            "title": "", "idle": False, "idle_seconds": 0.0, "active_for": 0.0,
            "in_app_for": 0.0, "summary": "",
            "text": "Desktop context is unavailable right now."}


def _collect_now() -> dict:
    from core import awareness
    snap = awareness.snapshot()
    try:
        line = awareness.summary_line()
    except Exception:
        line = ""
    try:
        text = awareness.describe()
    except Exception:
        text = ""
    app_raw = str(snap.get("app") or "")
    app_name = app_raw
    if app_raw:
        try:
            app_name = awareness._app_name(app_raw)
        except Exception:
            app_name = app_raw[:-4] if app_raw.lower().endswith(".exe") else app_raw
    return {
        "available": bool(snap.get("available")),
        "foreground": bool(snap.get("foreground")),
        "app": app_name,
        "app_raw": app_raw,
        "title": str(snap.get("title") or ""),
        "idle": bool(snap.get("is_idle")),
        "idle_seconds": _float(snap.get("idle_seconds")),
        "active_for": _float(snap.get("active_for")),
        "in_app_for": _float(snap.get("in_app_for")),
        "summary": line,
        "text": text,
    }


def _empty_system() -> dict:
    return {"cpu": None, "mem": None, "boot": 0.0, "uptime_seconds": 0.0,
            "uptime": "--", "processes": 0}


def _collect_system() -> dict:
    import psutil
    cpu = float(psutil.cpu_percent(interval=None))
    mem = float(psutil.virtual_memory().percent)
    boot = float(psutil.boot_time())
    up = max(0.0, time.time() - boot)
    try:
        procs = len(psutil.pids())
    except Exception:
        procs = 0
    return {"cpu": round(cpu, 1), "mem": round(mem, 1), "boot": boot,
            "uptime_seconds": up, "uptime": format_uptime(up), "processes": procs}


def _empty_watches() -> dict:
    return {"total": 0, "active": 0, "fired": 0, "items": []}


def _collect_watches() -> dict:
    from core import watches
    raw = watches.list_watches()
    items = []
    for w in raw or []:
        if not isinstance(w, dict):
            continue
        items.append({
            "id": w.get("id"),
            "kind": w.get("kind") or "",
            "summary": w.get("summary") or "",
            "message": w.get("message") or "",
            "enabled": bool(w.get("enabled")),
            "fired_count": _int(w.get("fired_count")),
            "last_fired": _float(w.get("last_fired")),
        })
    enabled = [w for w in items if w["enabled"]]
    return {"total": len(items), "active": len(enabled),
            "fired": sum(w["fired_count"] for w in items), "items": items}


def _empty_tasks() -> dict:
    counts = {k: 0 for k in _ACTIVE_TASK_STATUSES + _FINISHED_TASK_STATUSES}
    return {"total": 0, "active": 0, "counts": counts, "items": []}


def _collect_tasks() -> dict:
    from core.tasks import desktop as tasks_desktop
    eng = tasks_desktop.engine()
    raw = eng.list(12) if eng is not None else []
    counts = {k: 0 for k in _ACTIVE_TASK_STATUSES + _FINISHED_TASK_STATUSES}
    items = []
    for t in raw or []:
        if not isinstance(t, dict):
            continue
        status = str(t.get("status") or "")
        if status in counts:
            counts[status] += 1
        used = t.get("used") if isinstance(t.get("used"), dict) else {}
        budget = t.get("budget") if isinstance(t.get("budget"), dict) else {}
        items.append({
            "id": t.get("id"),
            "title": t.get("title") or "",
            "status": status,
            "agent": t.get("agent") or "",
            "used_seconds": _float(used.get("seconds")),
            "rounds": _int(used.get("rounds")),
            "budget_minutes": _int(budget.get("minutes")),
            "error": str(t.get("error") or "")[:200],
            "result": str(t.get("result") or "")[:300],
            "deliver": t.get("deliver") or "voice",
        })
    active = sum(counts[k] for k in _ACTIVE_TASK_STATUSES)
    return {"total": len(items), "active": active, "counts": counts, "items": items}


def _empty_routines() -> dict:
    return {"total": 0, "enabled": 0, "items": []}


def _collect_routines() -> dict:
    from core.routines import desktop as routines_desktop
    eng = routines_desktop.engine()
    raw = eng.list() if eng is not None else []
    items = []
    for r in raw or []:
        if not isinstance(r, dict):
            continue
        trigger = r.get("trigger") if isinstance(r.get("trigger"), dict) else {}
        kind = str(trigger.get("type") or "")
        try:
            schedule = eng.describe(r) if eng is not None else ""
        except Exception:
            schedule = ""
        next_ts = _float(r.get("next_ts"))
        next_label = ""
        if kind == "time" and next_ts and r.get("enabled"):
            try:
                next_label = time.strftime("%a %H:%M", time.localtime(next_ts))
            except Exception:
                next_label = ""
        items.append({
            "id": r.get("id"),
            "name": r.get("name") or "",
            "kind": r.get("kind") or "",
            "trigger": kind,
            "schedule": schedule,
            "enabled": bool(r.get("enabled")),
            "quiet": bool(r.get("quiet")),
            "next_ts": next_ts,
            "next_label": next_label,
            "runs": _int(r.get("runs")),
            "builtin": r.get("builtin") or "",
        })
    enabled = [r for r in items if r["enabled"]]
    return {"total": len(items), "enabled": len(enabled), "items": items}


def _collect_activity(limit: int = 12) -> list[dict]:
    from core import audit
    rows = []
    for e in audit.recent(limit) or []:
        if not isinstance(e, dict):
            continue
        rows.append({
            "time": e.get("time") or "",
            "ts": _float(e.get("ts")),
            "kind": e.get("kind") or "",
            "name": e.get("name") or "",
            "status": e.get("status") or "ok",
            "detail": e.get("detail") or "",
            "duration_ms": _int(e.get("duration_ms")),
        })
    return rows


def _empty_memory() -> dict:
    return {"facts": 0, "latest": []}


def _collect_memory() -> dict:
    from memory import memory_manager
    rows = memory_manager.all_entries_for_ui() or []
    latest = [{
        "category": r.get("category") or "",
        "key": r.get("key") or "",
        "value": str(r.get("value") or "")[:120],
        "updated": r.get("updated") or "",
    } for r in rows[:6] if isinstance(r, dict)]
    # Temporal knowledge graph counts travel with the memory section so the
    # spoken summary (when it has real data) can mention them. A broken graph
    # must not take the profile section down, so this part guards itself.
    graph_sec = {"current": 0, "entities": 0, "total": 0, "last_consolidated": 0.0}
    try:
        from memory import graph
        g = graph.stats() or {}
        graph_sec = {
            "current": _int(g.get("current")),
            "entities": _int(g.get("entities")),
            "total": _int(g.get("facts")),
            "last_consolidated": _float(g.get("last_consolidated")),
        }
    except Exception:
        pass
    return {"facts": len(rows), "latest": latest, "graph": graph_sec}


def _empty_episodes() -> dict:
    return {"turns": 0, "oldest": 0.0, "newest": 0.0}


def _collect_episodes() -> dict:
    from memory import episodes
    s = episodes.stats() or {}
    return {"turns": _int(s.get("turns")), "oldest": _float(s.get("oldest")),
            "newest": _float(s.get("newest"))}


# ── gather ───────────────────────────────────────────────────────────────────

def _safe(fn, default, errors: dict, key: str):
    try:
        return fn()
    except Exception as e:
        errors[key] = f"{type(e).__name__}: {e}"
        return default


def gather(now: float | None = None) -> dict:
    """Collect every SITREP section. Never raises; per-section errors go in
    `errors` and the section keeps its empty shape."""
    ts = _float(time.time() if now is None else now, 0.0) or time.time()
    try:
        dt = datetime.fromtimestamp(ts)
    except Exception:
        dt = datetime.now()
        ts = time.time()

    errors: dict[str, str] = {}
    identity = _safe(_collect_identity, _empty_identity(), errors, "identity")
    now_info = _safe(_collect_now, _empty_now(), errors, "now")
    system = _safe(_collect_system, _empty_system(), errors, "system")
    watches_sec = _safe(_collect_watches, _empty_watches(), errors, "watches")
    tasks = _safe(_collect_tasks, _empty_tasks(), errors, "tasks")
    routines = _safe(_collect_routines, _empty_routines(), errors, "routines")
    activity = _safe(lambda: _collect_activity(12), [], errors, "activity")
    memory_sec = _safe(_collect_memory, _empty_memory(), errors, "memory")
    episodes_sec = _safe(_collect_episodes, _empty_episodes(), errors, "episodes")

    ident = identity if isinstance(identity, dict) else _empty_identity()
    return {
        "generated": ts,
        "clock": dt.strftime("%H:%M"),
        "clock_seconds": dt.strftime("%H:%M:%S"),
        "date": dt.strftime("%a %d %b %Y"),
        "date_long": dt.strftime("%A %d %B %Y"),
        "day": dt.strftime("%A"),
        "greeting": greeting(dt.hour),
        "assistant_name": str(ident.get("assistant_name") or "JARVIS"),
        "user_name": str(ident.get("user_name") or ""),
        "identity": ident,
        "now": now_info,
        "system": system,
        "watches": watches_sec,
        "tasks": tasks,
        "routines": routines,
        "activity": activity,
        "memory": memory_sec,
        "episodes": episodes_sec,
        "errors": errors,
    }


# ── spoken summary ───────────────────────────────────────────────────────────

def summary(data: dict | None = None) -> str:
    """A short spoken situation report built from `gather()` data.

    Passing `data` lets the tool summarise the exact snapshot it gathered.
    Never raises; a broken snapshot becomes a plain sentence saying so.
    """
    try:
        d = gather() if not isinstance(data, dict) else data

        def section(key: str) -> dict:
            v = d.get(key)
            return v if isinstance(v, dict) else {}

        ident = section("identity")
        user = str(d.get("user_name") or ident.get("user_name") or "").strip()
        greet = str(d.get("greeting") or "").strip()
        first = greet + (f", {user}" if user else "")
        parts: list[str] = []
        if first:
            parts.append(first + ".")

        clock = str(d.get("clock") or "").strip()
        date_long = str(d.get("date_long") or d.get("date") or "").strip()
        if clock and date_long:
            parts.append(f"It is {clock} on {date_long}.")

        now = section("now")
        now_text = str(now.get("text") or "").strip()
        if now_text:
            parts.append(now_text)
        elif now.get("summary"):
            parts.append(f"Right now: {now.get('summary')}.")

        tasks = section("tasks")
        watches_sec = section("watches")
        routines = section("routines")
        t_active = _int(tasks.get("active"))
        w_active = _int(watches_sec.get("active"))
        r_enabled = _int(routines.get("enabled"))
        parts.append(
            f"Background: {t_active} {_plural(t_active, 'background task')} active, "
            f"{w_active} {_plural(w_active, 'watch', 'watches')} armed, and "
            f"{r_enabled} {_plural(r_enabled, 'routine')} enabled."
        )

        system = section("system")
        cpu, mem = system.get("cpu"), system.get("mem")
        if cpu is not None and mem is not None:
            try:
                loaded = float(cpu) >= 85 or float(mem) >= 90
                label = "System under load" if loaded else "Systems nominal"
                parts.append(
                    f"{label}: CPU {float(cpu):.0f}%, memory {float(mem):.0f}%, "
                    f"uptime {system.get('uptime') or '--'}."
                )
            except (TypeError, ValueError):
                parts.append("System telemetry is unavailable.")
        else:
            parts.append("System telemetry is unavailable.")

        memory_sec = section("memory")
        episodes_sec = section("episodes")
        facts = _int(memory_sec.get("facts"))
        turns = _int(episodes_sec.get("turns"))
        if facts or turns:
            parts.append(
                f"I hold {facts} remembered {_plural(facts, 'fact')} and "
                f"{turns} recorded conversation {_plural(turns, 'turn')}."
            )
        else:
            parts.append("I have not stored any facts or conversation turns yet.")

        graph_sec = memory_sec.get("graph") if isinstance(memory_sec.get("graph"), dict) else {}
        g_current = _int(graph_sec.get("current"))
        if g_current:
            g_entities = _int(graph_sec.get("entities"))
            parts.append(
                f"The knowledge graph holds {g_current} current "
                f"{_plural(g_current, 'fact')} across {g_entities} "
                f"{_plural(g_entities, 'entity', 'entities')}."
            )

        activity = d.get("activity") if isinstance(d.get("activity"), list) else []
        if activity and isinstance(activity[0], dict):
            top = activity[0]
            name = str(top.get("name") or "").strip()
            kind = str(top.get("kind") or "event").strip()
            status = str(top.get("status") or "ok").strip()
            if name:
                parts.append(f"The last recorded action was {kind} {name} ({status}).")

        return " ".join(parts)
    except Exception as e:
        return f"I could not assemble a situation report just now: {e}"


# ── boot checklist ───────────────────────────────────────────────────────────

def boot_checks(assistant_name: str = "", data: dict | None = None) -> list[dict]:
    """The lines the boot sequence reveals one by one.

    Each entry is `{"label": str, "detail": str, "ok": bool}`. `ok=False` marks
    a subsystem that could not be read — honest, and never a reason to fail.
    """
    try:
        d = gather() if not isinstance(data, dict) else data

        def section(key: str) -> dict:
            v = d.get(key)
            return v if isinstance(v, dict) else {}

        checks: list[dict] = []

        def add(label: str, detail: str, ok: bool = True) -> None:
            checks.append({"label": label, "detail": str(detail), "ok": bool(ok)})

        ident = section("identity")
        name = (assistant_name or ident.get("assistant_name")
                or d.get("assistant_name") or "JARVIS")
        engine = str(ident.get("engine") or "ENGINE")
        voice = str(ident.get("voice") or "--")
        add("NEURAL LINK", f"{str(name).upper()} · {engine} · {voice}")

        system = section("system")
        cpu, mem = system.get("cpu"), system.get("mem")
        if cpu is not None and mem is not None:
            try:
                add("CORE TELEMETRY",
                    f"CPU {float(cpu):.0f}% · MEM {float(mem):.0f}% · "
                    f"UP {system.get('uptime') or '--'}")
            except (TypeError, ValueError):
                add("CORE TELEMETRY", "telemetry unavailable", False)
        else:
            add("CORE TELEMETRY", "telemetry unavailable", False)

        memory_sec = section("memory")
        episodes_sec = section("episodes")
        facts = _int(memory_sec.get("facts"))
        turns = _int(episodes_sec.get("turns"))
        add("MEMORY CORE",
            f"{facts} {_plural(facts, 'fact')} · {turns} {_plural(turns, 'turn')}")

        watches_sec = section("watches")
        add("WATCH ENGINE",
            f"{_int(watches_sec.get('active'))} armed · "
            f"{_int(watches_sec.get('total'))} stored")

        routines = section("routines")
        add("ROUTINES",
            f"{_int(routines.get('enabled'))} enabled · "
            f"{_int(routines.get('total'))} defined")

        tasks = section("tasks")
        t_active = _int(tasks.get("active"))
        add("TASK QUEUE", f"{t_active} active" if t_active else "idle")

        now = section("now")
        if now.get("available"):
            detail = str(now.get("summary") or now.get("app") or "available")
            if not now.get("summary") and now.get("title"):
                detail = f"{detail} · {now.get('title')}"
            add("DESKTOP CONTEXT", detail, True)
        else:
            add("DESKTOP CONTEXT", "unavailable", False)
        return checks
    except Exception as e:
        return [{"label": "DIAGNOSTICS", "detail": f"unavailable — {e}", "ok": False}]
