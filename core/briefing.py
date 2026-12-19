"""core/briefing.py — the morning briefing: what happened while you slept.

WHAT IT IS
    The opening briefing used to be a greeting plus the news. This gathers the
    things the assistant now actually knows and lays them out in one place:

      * the last overnight consolidation (summary + open threads)
      * facts added to the knowledge graph in the last 24 hours
      * where yesterday went, from the privacy-filtered workspace journal
      * background tasks still running and watches still armed (from sitrep)
      * calendar and inbox sections from Google Calendar/Gmail, when connected

    `render_markdown()` is what the content panel shows; `render_notes()` is a
    short plain-text block main.py injects into the briefing prompt so the
    spoken part can mention whatever matters. Both return "" / [] when there
    is nothing worth saying — the news-only briefing stays exactly as it was.

NEVER RAISES
    Each section is collected behind its own try/except and records its error
    in `data["errors"]`; a broken subsystem costs its section, never the
    morning.
"""
from __future__ import annotations

import time
from datetime import datetime, timedelta


def _bounds(now: float):
    dt = datetime.fromtimestamp(now)
    today = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    return dt, yesterday.timestamp(), today.timestamp()


def _safe(errors: dict, key: str, fn, default):
    try:
        return fn()
    except Exception as e:
        errors[key] = f"{type(e).__name__}: {e}"
        return default


def _fmt_duration(seconds) -> str:
    minutes = int(max(0.0, float(seconds or 0.0)) // 60)
    if minutes < 60:
        return f"{minutes}m"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h" if not minutes else f"{hours}h{minutes:02d}m"


def _calendar_public(rows) -> dict:
    events = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        when = str(r.get("when") or "").strip()
        if not when:
            when = " ".join(p for p in (str(r.get("day") or "").strip(),
                                        str(r.get("time") or "").strip()) if p)
        events.append({"time": when, "title": str(r.get("title") or "").strip()[:160]})
    return {"connected": True, "events": events}


def _inbox_public(rows) -> dict:
    from core import google
    unread = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        raw_from = str(r.get("from") or "")
        who = google.display_sender(raw_from) or raw_from
        unread.append({
            "from": " ".join(who.split())[:60],
            "subject": " ".join(str(r.get("subject") or "").split())[:120],
        })
    return {"connected": True, "unread": unread}


def _calendar_section(ts: float) -> dict:
    """Today's calendar events when Google is connected; connected=False otherwise."""
    from core import google
    if not google.status().get("connected"):
        return {"connected": False, "events": []}
    return _calendar_public(google.upcoming_events(days=1, limit=6, now=ts))


def _inbox_section() -> dict:
    """Unread Gmail messages when Google is connected; connected=False otherwise."""
    from core import google
    if not google.status().get("connected"):
        return {"connected": False, "unread": []}
    return _inbox_public(google.list_unread(limit=5))


def gather(now: float | None = None) -> dict:
    """Collect every briefing section. Never raises."""
    ts = time.time() if now is None else float(now)
    dt, y_start, t_start = _bounds(ts)
    errors: dict[str, str] = {}

    def _base():
        from core import sitrep
        return sitrep.gather(ts)

    base = _safe(errors, "base", _base, {}) or {}

    def _digest():
        from memory import consolidate
        return consolidate.last_digest()

    digest = _safe(errors, "digest", _digest,
                   {"text": "", "summary": "", "threads": [], "at": 0.0})

    def _knowledge():
        from memory import graph
        st = graph.stats()
        recent = graph.recent_facts(ts - 86400, limit=8)
        return {"stats": st, "recent": recent}

    knowledge = _safe(errors, "knowledge", _knowledge,
                      {"stats": {}, "recent": []})

    def _workspace():
        from core import workspace
        return {"yesterday": workspace.summary_since(y_start, t_start, top=4),
                "today": workspace.summary_since(t_start, ts, top=3)}

    workspace_sec = _safe(errors, "workspace", _workspace,
                          {"yesterday": [], "today": []})

    tasks = base.get("tasks") if isinstance(base.get("tasks"), dict) else {}
    watches = base.get("watches") if isinstance(base.get("watches"), dict) else {}

    def _connected():
        from core import google
        return bool(google.status().get("connected"))

    connected = bool(_safe(errors, "google", _connected, False))
    raw_cal = None
    raw_inbox = None
    if connected:
        def _fetch_calendar():
            from core import google
            return google.upcoming_events(days=1, limit=6, now=ts)

        def _fetch_inbox():
            from core import google
            return google.list_unread(limit=5)

        raw_cal = _safe(errors, "calendar", _fetch_calendar, None)
        raw_inbox = _safe(errors, "inbox", _fetch_inbox, None)

    calendar_sec = (_calendar_public(raw_cal) if raw_cal is not None
                    else {"connected": False, "events": []})
    inbox_sec = (_inbox_public(raw_inbox) if raw_inbox is not None
                 else {"connected": False, "unread": []})

    empty_triage = {"connected": False, "counts": {}, "priority": [],
                    "suspicious": 0,
                    "calendar": {"today_count": 0, "conflicts": [],
                                 "next": None, "notes": []}}

    def _triage_section():
        from core import triage
        return triage.quick_summary(raw_cal or [], raw_inbox or [], ts)

    triage_sec = (_safe(errors, "triage", _triage_section, empty_triage)
                  if connected else empty_triage)

    empty_brain = {"configured": False, "notes": []}

    def _brain_section():
        from core import secondbrain
        st = secondbrain.vault_status()
        if not (st.get("configured") and st.get("exists")):
            return empty_brain
        rows = secondbrain.list_recent_notes(limit=5)
        notes = []
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            notes.append({
                "path": " ".join(str(r.get("path") or "").split())[:200],
                "title": " ".join(str(r.get("title") or "").split())[:160],
                "modified": str(r.get("modified") or "")[:40],
            })
        return {"configured": True, "notes": notes}

    brain_sec = _safe(errors, "second_brain", _brain_section, empty_brain)

    empty_github = {"configured": False, "notifications": []}

    def _github_section():
        from core import github
        if not github.github_status().get("configured"):
            return empty_github
        rows = github.notifications(limit=5)
        notes = []
        for r in rows or []:
            if not isinstance(r, dict):
                continue
            title = " ".join(str(r.get("title") or "").split())[:140]
            if not title:
                continue
            notes.append({
                "id": str(r.get("id") or "")[:64],
                "title": title,
                "type": str(r.get("type") or "")[:40],
                "repo": " ".join(str(r.get("repo") or "").split())[:120],
                "reason": str(r.get("reason") or "")[:40],
                "updated": str(r.get("updated") or "")[:40],
                "unread": bool(r.get("unread", True)),
                "url": str(r.get("url") or "")[:400],
            })
        return {"configured": True, "notifications": notes}

    github_sec = _safe(errors, "github", _github_section, empty_github)

    empty_crm = {"contacts": 0, "due": [], "due_count": 0}

    def _crm_section():
        from core import crm
        summary = crm.briefing_section(now=ts)
        due = []
        for r in (summary.get("due") or [])[:5]:
            if not isinstance(r, dict):
                continue
            name = " ".join(str(r.get("name") or "").split())[:120]
            if not name:
                continue
            due.append({
                "id": str(r.get("id") or "")[:60],
                "name": name,
                "company": " ".join(str(r.get("company") or "").split())[:120],
                "follow_up": str(r.get("follow_up") or "")[:10],
                "follow_up_note": " ".join(
                    str(r.get("follow_up_note") or "").split())[:200],
                "days_overdue": max(0, int(r.get("days_overdue") or 0)),
            })
        return {
            "contacts": max(0, int(summary.get("total") or 0)),
            "due": due,
            "due_count": max(0, int(summary.get("due_count") or 0)),
        }

    crm_sec = _safe(errors, "crm", _crm_section, empty_crm)

    return {
        "generated": ts,
        "date": dt.strftime("%A %d %B %Y"),
        "clock": dt.strftime("%H:%M"),
        "digest": digest if isinstance(digest, dict) else {"text": "", "summary": "", "threads": [], "at": 0.0},
        "knowledge": knowledge if isinstance(knowledge, dict) else {"stats": {}, "recent": []},
        "workspace": workspace_sec if isinstance(workspace_sec, dict) else {"yesterday": [], "today": []},
        "tasks": {"active": int(tasks.get("active") or 0),
                  "items": [t for t in (tasks.get("items") or [])
                            if isinstance(t, dict) and t.get("status") in
                            ("queued", "running", "paused")][:5]},
        "watches": {"active": int(watches.get("active") or 0)},
        "calendar": (calendar_sec if isinstance(calendar_sec, dict)
                     else {"connected": False, "events": []}),
        "inbox": (inbox_sec if isinstance(inbox_sec, dict)
                  else {"connected": False, "unread": []}),
        "triage": (triage_sec if isinstance(triage_sec, dict)
                   else empty_triage),
        "second_brain": (brain_sec if isinstance(brain_sec, dict)
                         else empty_brain),
        "github": (github_sec if isinstance(github_sec, dict)
                   else empty_github),
        "crm": (crm_sec if isinstance(crm_sec, dict) else empty_crm),
        "errors": errors,
    }


def _fact_short(row: dict) -> str:
    return f"{row.get('subject')} · {row.get('predicate')} → {row.get('object')}"


def _has_content(data: dict) -> bool:
    digest = data.get("digest") or {}
    if digest.get("summary") or digest.get("threads"):
        return True
    if (data.get("knowledge") or {}).get("recent"):
        return True
    ws = data.get("workspace") or {}
    if ws.get("yesterday"):
        return True
    if (data.get("tasks") or {}).get("active"):
        return True
    if (data.get("watches") or {}).get("active"):
        return True
    if (data.get("calendar") or {}).get("events") or (data.get("inbox") or {}).get("unread"):
        return True
    tri = data.get("triage") if isinstance(data.get("triage"), dict) else {}
    tri_cal = tri.get("calendar") if isinstance(tri.get("calendar"), dict) else {}
    if tri.get("priority") or tri_cal.get("conflicts") or tri.get("suspicious"):
        return True
    brain = data.get("second_brain")
    if isinstance(brain, dict) and brain.get("notes"):
        return True
    gh = data.get("github")
    if isinstance(gh, dict) and gh.get("notifications"):
        return True
    crm_sec = data.get("crm")
    if isinstance(crm_sec, dict) and crm_sec.get("due"):
        return True
    return False


def render_markdown(data: dict | None = None) -> str:
    """The panel view. Returns "" when there is nothing beyond the greeting."""
    d = data if isinstance(data, dict) else {}
    if not _has_content(d):
        return ""
    lines = [f"# Morning briefing — {d.get('date', '')}, {d.get('clock', '')}".rstrip(", "), ""]

    digest = d.get("digest") or {}
    summary = str(digest.get("summary") or "").strip()
    threads = [str(t) for t in (digest.get("threads") or []) if str(t).strip()]
    if summary or threads:
        lines += ["## While you slept", ""]
        if summary:
            lines += [summary, ""]
        if threads:
            lines.append("**Open threads**")
            lines += [f"- {t}" for t in threads[:6]]
            lines.append("")

    recent = (d.get("knowledge") or {}).get("recent") or []
    if recent:
        lines += ["## New in memory", ""]
        lines += [f"- {_fact_short(r)}" for r in recent[:8]]
        lines.append("")

    ws = d.get("workspace") or {}
    yday = ws.get("yesterday") or []
    if yday:
        lines += ["## Yesterday on the computer", ""]
        for row in yday[:4]:
            top = ", ".join(str(t.get("title") or "") for t in (row.get("titles") or [])[:2]
                            if t.get("title"))
            minutes = int(float(row.get("seconds") or 0) // 60)
            if minutes < 5 and len(yday) > 1:
                continue
            lines.append(f"- {row.get('name') or row.get('app')} — "
                         f"{_fmt_duration(row.get('seconds'))}"
                         + (f" ({top})" if top else ""))
        lines.append("")

    tri = d.get("triage") if isinstance(d.get("triage"), dict) else {}
    if tri.get("connected"):
        priority = [e for e in (tri.get("priority") or []) if isinstance(e, dict)]
        tri_cal = tri.get("calendar") if isinstance(tri.get("calendar"), dict) else {}
        conflicts = [c for c in (tri_cal.get("conflicts") or [])
                     if isinstance(c, dict)]
        suspicious = int(tri.get("suspicious") or 0)
        if priority or conflicts or suspicious:
            lines += ["## Triage", ""]
            for email in priority[:4]:
                label = ("Needs a reply" if email.get("bucket") == "needs_reply"
                         else "Action needed")
                item = f"- {label}: {email.get('from') or 'someone'}"
                if email.get("subject"):
                    item += f" — {email.get('subject')}"
                if email.get("why"):
                    item += f" ({email.get('why')})"
                lines.append(item)
            for conflict in conflicts[:3]:
                lines.append(f"- Calendar overlap: {conflict.get('a')} and "
                             f"{conflict.get('b')}")
            if suspicious:
                lines.append(f"- {suspicious} email"
                             f"{'s' if suspicious != 1 else ''} contain"
                             f"{'s' if suspicious == 1 else ''} instruction-like "
                             f"text — treat with caution.")
            lines.append("")

    cal = (d.get("calendar") or {}).get("events") or []
    if cal:
        lines += ["## Calendar", ""]
        lines += ["- " + " ".join(p for p in (str(e.get("time") or "").strip(),
                                               str(e.get("title") or "").strip()) if p)
                  for e in cal[:6]]
        lines.append("")

    inbox = (d.get("inbox") or {}).get("unread") or []
    if inbox:
        lines += ["## Inbox", ""]
        lines += [f"- {m.get('from', '')}: {m.get('subject', '')}".rstrip(": ") for m in inbox[:6]]
        lines.append("")

    brain = d.get("second_brain") if isinstance(d.get("second_brain"), dict) else {}
    brain_notes = [n for n in (brain.get("notes") or []) if isinstance(n, dict)]
    if brain_notes:
        lines += ["## Second brain", ""]
        for note in brain_notes[:5]:
            path = str(note.get("path") or "").strip()
            title = str(note.get("title") or "").strip()
            if path and title and title != path:
                line = f"- {path} — {title}"
            else:
                line = f"- {path or title or '(note)'}"
            if note.get("modified"):
                line += f" (modified {note.get('modified')})"
            lines.append(line)
        lines.append("")

    gh = d.get("github") if isinstance(d.get("github"), dict) else {}
    gh_rows = [n for n in (gh.get("notifications") or [])
               if isinstance(n, dict)]
    if gh_rows:
        lines += ["## GitHub", ""]
        for item in gh_rows[:5]:
            repo = str(item.get("repo") or "").strip()
            title = str(item.get("title") or "").strip()
            head = (f"{repo}: " if repo else "") + (title or "(notification)")
            meta = []
            if item.get("type"):
                meta.append(str(item["type"]))
            if item.get("reason"):
                meta.append(str(item["reason"]))
            if item.get("updated"):
                meta.append(str(item["updated"])[:16])
            line = "- " + head
            if meta:
                line += " (" + ", ".join(meta) + ")"
            lines.append(line)
        lines.append("")

    crm_sec = d.get("crm") if isinstance(d.get("crm"), dict) else {}
    crm_due = [r for r in (crm_sec.get("due") or []) if isinstance(r, dict)]
    if crm_due:
        lines += ["## CRM follow-ups", ""]
        for row in crm_due[:5]:
            name = str(row.get("name") or "(contact)").strip()
            if row.get("company"):
                name += f" ({row.get('company')})"
            line = "- " + name
            if row.get("follow_up"):
                line += f" — follow-up {row.get('follow_up')}"
            overdue = int(row.get("days_overdue") or 0)
            if overdue > 0:
                line += (f" ({overdue} day"
                         f"{'s' if overdue != 1 else ''} overdue)")
            if row.get("follow_up_note"):
                line += f": {row.get('follow_up_note')}"
            lines.append(line)
        lines.append("")

    tasks = d.get("tasks") or {}
    watches = d.get("watches") or {}
    if int(tasks.get("active") or 0) or int(watches.get("active") or 0):
        lines += ["## Still active", ""]
        if int(tasks.get("active") or 0):
            lines.append(f"- {int(tasks['active'])} background "
                         f"task{'s' if int(tasks['active']) != 1 else ''} running")
            for t in (tasks.get("items") or [])[:4]:
                lines.append(f"  - {t.get('title') or 'task'} ({t.get('status')})")
        if int(watches.get("active") or 0):
            lines.append(f"- {int(watches['active'])} "
                         f"watch{'es' if int(watches['active']) != 1 else ''} armed")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def points(data: dict | None = None) -> list[str]:
    """Short plain sentences a spoken briefing can draw on."""
    d = data if isinstance(data, dict) else {}
    out: list[str] = []
    digest = d.get("digest") or {}
    summary = str(digest.get("summary") or "").strip()
    if summary:
        out.append("While you slept: " + summary)
    threads = [str(t) for t in (digest.get("threads") or []) if str(t).strip()]
    if threads:
        out.append("Open threads: " + "; ".join(threads[:4]) + ".")
    recent = (d.get("knowledge") or {}).get("recent") or []
    if recent:
        out.append("New in memory: " + "; ".join(_fact_short(r) for r in recent[:4]) + ".")
    yday = ((d.get("workspace") or {}).get("yesterday") or [])
    shown = [r for r in yday[:3] if float(r.get("seconds") or 0) >= 300]
    if shown:
        out.append("Yesterday on the computer: " + "; ".join(
            f"{r.get('name') or r.get('app')} for {_fmt_duration(r.get('seconds'))}"
            for r in shown) + ".")
    active = int((d.get("tasks") or {}).get("active") or 0)
    if active:
        out.append(f"{active} background task{'s' if active != 1 else ''} still running.")
    watches = int((d.get("watches") or {}).get("active") or 0)
    if watches:
        out.append(f"{watches} watch{'es' if watches != 1 else ''} armed.")
    from core import outcome
    cal = [e for e in ((d.get("calendar") or {}).get("events") or [])
           if isinstance(e, dict)]
    if cal:
        bits = []
        for e in cal[:4]:
            when = str(e.get("time") or "").strip()
            title = str(e.get("title") or "").strip()
            bits.append(f"{when} {title}".strip())
        body = "; ".join(b for b in bits if b)
        line = f"{len(cal)} calendar item{'s' if len(cal) != 1 else ''} today"
        if body:
            line += f": {body}"
        out.append(outcome.untrusted("calendar", line + "."))
    inbox = [m for m in ((d.get("inbox") or {}).get("unread") or [])
             if isinstance(m, dict)]
    if inbox:
        first = inbox[0]
        who = str(first.get("from") or "").strip()
        subj = str(first.get("subject") or "").strip()
        detail = ""
        if who:
            detail = f" — latest from {who}" + (f": {subj}" if subj else "")
        line = f"{len(inbox)} unread email{'s' if len(inbox) != 1 else ''}{detail}."
        out.append(outcome.untrusted("inbox", line))
    tri = d.get("triage") if isinstance(d.get("triage"), dict) else {}
    priority = [e for e in (tri.get("priority") or []) if isinstance(e, dict)]
    if priority:
        first = priority[0]
        detail = f" - first: {first.get('from') or 'someone'}"
        if first.get("subject"):
            detail += f" — {first.get('subject')}"
        out.append(outcome.untrusted(
            "triage", f"Inbox triage: {len(priority)} need attention{detail}."))
    conflicts = [c for c in (((tri.get("calendar") or {})
                              if isinstance(tri.get("calendar"), dict) else {})
                             .get("conflicts") or []) if isinstance(c, dict)]
    if conflicts:
        out.append(outcome.untrusted(
            "triage", f"{len(conflicts)} calendar overlap"
                      f"{'s' if len(conflicts) != 1 else ''} in the next 24 hours."))
    suspicious = int(tri.get("suspicious") or 0)
    if suspicious:
        out.append(outcome.untrusted(
            "triage", f"{suspicious} email{'s' if suspicious != 1 else ''} "
                      f"contain{'s' if suspicious == 1 else ''} instruction-like "
                      f"text - treat with caution."))
    brain = d.get("second_brain") if isinstance(d.get("second_brain"), dict) else {}
    brain_notes = [n for n in (brain.get("notes") or []) if isinstance(n, dict)]
    if brain_notes:
        names = [str(n.get("title") or n.get("path") or "").strip()
                 for n in brain_notes[:3]]
        names = [n for n in names if n]
        line = (f"{len(brain_notes)} recent Obsidian note"
                f"{'s' if len(brain_notes) != 1 else ''}")
        if names:
            line += ": " + "; ".join(names)
        out.append(outcome.untrusted("second-brain", line + "."))
    gh = d.get("github") if isinstance(d.get("github"), dict) else {}
    gh_rows = [n for n in (gh.get("notifications") or [])
               if isinstance(n, dict)]
    if gh_rows:
        first = gh_rows[0]
        detail = ""
        if first.get("repo"):
            detail = f" - first: {first.get('repo')}"
            if first.get("title"):
                detail += f": {first.get('title')}"
        out.append(outcome.untrusted(
            "github", f"{len(gh_rows)} GitHub notification"
                      f"{'s' if len(gh_rows) != 1 else ''} waiting{detail}."))
    crm_sec = d.get("crm") if isinstance(d.get("crm"), dict) else {}
    crm_due = [r for r in (crm_sec.get("due") or []) if isinstance(r, dict)]
    if crm_due:
        count = max(len(crm_due), int(crm_sec.get("due_count") or 0))
        first = crm_due[0]
        detail = ""
        if first.get("name"):
            detail = f" — first: {first.get('name')}"
        out.append(outcome.untrusted(
            "crm",
            f"{count} CRM follow-up{'s' if count != 1 else ''} due{detail}."))
    return out


def render_notes(data: dict | None = None, max_chars: int = 900) -> str:
    """The block injected into the briefing prompt; "" when nothing to say."""
    lines: list[str] = []
    used = 0
    for p in points(data):
        if used + len(p) + 1 > max_chars:
            break
        lines.append(p)
        used += len(p) + 1
    return "\n".join(lines)
