"""actions/heartbeat.py — the model-facing door to the heartbeat daemon.

The heartbeat (core/heartbeat.py) wakes on an interval, reads
memory/HEARTBEAT.md and only interrupts the user when one of the checks needs
attention. This action lets the assistant show that state, edit the checklist
("add 'check my unread email' to your heartbeat"), change the schedule or
quiet hours, and ask for an immediate check.

`run` normally wakes the daemon thread and returns at once. When the daemon
is not running (tests, headless use) it runs one check inline and delivers a
notification through the thread-safe `player` methods.
"""
from __future__ import annotations

from datetime import datetime

from core import heartbeat as hb
from core import outcome
from memory import config_manager


def _fmt_ts(ts) -> str:
    try:
        value = float(ts or 0.0)
    except (TypeError, ValueError):
        return "never"
    if value <= 0:
        return "never"
    try:
        return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
    except (OverflowError, OSError, ValueError):
        return "unknown"


def _notify_for_player(player):
    """A notify callback that uses only the thread-safe JarvisUI methods."""
    alert = getattr(player, "show_alert", None) if player is not None else None
    log = getattr(player, "write_log", None) if player is not None else None

    def notify(message: str) -> None:
        if callable(log):
            try:
                log(f"HEARTBEAT: {message}")
            except Exception:
                pass
        if callable(alert):
            try:
                alert("HEARTBEAT", str(message),
                      "Periodic check from HEARTBEAT.md", "info")
            except Exception:
                pass

    return notify


def _status_text() -> str:
    st = hb.status()
    when = "on" if st["enabled"] else "off"
    quiet = st["quiet_hours"] or "off"
    quiet_note = " (quiet now)" if st["in_quiet"] else ""
    lines = [
        f"Heartbeat: {when} · every {st['interval_minutes']} min · "
        f"quiet hours {quiet}{quiet_note}",
        f"Daemon: {'running' if st['running'] else 'not running'}",
        f"Last check: {_fmt_ts(st['last_check'])}"
        + (f" ({st['last_status']})" if st["last_status"] else ""),
        f"Last alert: {_fmt_ts(st['last_notify'])}",
    ]
    checks = st["checks"] or []
    if checks:
        lines.append(f"Checks in HEARTBEAT.md ({len(checks)}):")
        lines += [f"{i}. {c}" for i, c in enumerate(checks, 1)]
    else:
        lines.append("Checks in HEARTBEAT.md: none yet — the heartbeat stays silent "
                     "until a check is added.")
    recent = [r for r in (st.get("recent") or []) if isinstance(r, dict) and r.get("message")]
    if recent:
        lines.append("Recent heartbeat alerts:")
        lines += [f"- {_fmt_ts(r.get('at'))}: {r['message']}" for r in recent[-3:]]
    return "\n".join(lines)


def _bool_value(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("0", "false", "no", "off", "")
    return bool(value)


def _run_action(player) -> str:
    if hb.trigger_now():
        return outcome.done(
            "heartbeat", triggered=True,
            note=("a check started in the background; it stays silent unless "
                  "something on the checklist needs attention"))
    result = hb.run_once(notify=_notify_for_player(player))
    result_status = str(result.get("status") or "")
    if result_status == "notified":
        return outcome.done("heartbeat", result="notified",
                            message=result.get("message") or "",
                            note="the alert was shown to the user")
    if result_status == "error":
        return outcome.failed(
            "heartbeat",
            f"the heartbeat check failed: {result.get('reason') or 'model unavailable'}")
    reason = result.get("reason") or "nothing needs attention"
    return outcome.done("heartbeat", result="silent", reason=reason)


def heartbeat(parameters: dict, player=None) -> str:
    """Manage or run the periodic HEARTBEAT.md self-check. Never raises."""
    try:
        p = parameters if isinstance(parameters, dict) else {}
        action = str(p.get("action") or "status").strip().lower()

        if action == "status":
            return _status_text()

        if action in ("run", "run_now", "check", "trigger"):
            return _run_action(player)

        if action in ("add_check", "add"):
            text = " ".join(str(p.get("text") or p.get("check") or "").split())
            if not text:
                return outcome.failed(
                    "heartbeat",
                    "what should the heartbeat check for? give text "
                    "(e.g. 'any unread email from my manager')")
            cleaned = hb.normalise_check(text)
            if not cleaned:
                return outcome.failed("heartbeat", "a heartbeat check needs some words")
            try:
                checks = hb.add_check(cleaned)
            except ValueError as e:
                return outcome.failed("heartbeat", str(e))
            return outcome.done("heartbeat", added=cleaned,
                                total=len(checks))

        if action in ("remove_check", "remove"):
            target = p.get("target")
            if target is None or (isinstance(target, str) and not target.strip()):
                target = p.get("check")
            if target is None or (isinstance(target, str) and not target.strip()):
                return outcome.failed(
                    "heartbeat",
                    "which check? give its number from the list or words from the check")
            try:
                remaining, removed = hb.remove_check(target)
            except ValueError as e:
                return outcome.failed("heartbeat", str(e))
            return outcome.done("heartbeat", removed=removed,
                                remaining=len(remaining))

        if action in ("configure", "set", "config", "update"):
            fields = {}
            if p.get("enabled") is not None:
                fields["enabled"] = _bool_value(p.get("enabled"))
            if p.get("interval_minutes") is not None:
                fields["interval_minutes"] = p.get("interval_minutes")
            if p.get("quiet_hours") is not None:
                fields["quiet_hours"] = str(p.get("quiet_hours"))
            if not fields:
                return outcome.failed(
                    "heartbeat",
                    "configure needs enabled, interval_minutes or quiet_hours "
                    "(quiet_hours='' turns quiet hours off)")
            try:
                conf = config_manager.save_heartbeat_config(**fields)
            except (ValueError, TypeError) as e:
                return outcome.failed("heartbeat", str(e))
            return outcome.done(
                "heartbeat", enabled=conf["enabled"],
                interval_minutes=conf["interval_minutes"],
                quiet_hours=conf["quiet_hours"] or "off")

        return ("Unknown heartbeat action. Use one of: status, run, "
                "add_check, remove_check, configure.")
    except Exception as e:
        return outcome.failed("heartbeat", f"the heartbeat could not be used: {e}")


TOOL = {
    "name": "heartbeat",
    "description": (
        "Manage JARVIS's quiet periodic self-check (HEARTBEAT.md). Each cycle "
        "checks the user's standing checks against local state (time, tasks, "
        "watches, connected Google calendar/inbox) and interrupts only when "
        "something genuinely needs attention. action=status shows whether it "
        "is on, the interval, quiet hours, the checklist and recent alerts; "
        "action=run starts a check now; action=add_check with text adds one "
        "check (e.g. 'flag failed background tasks'); action=remove_check with "
        "target (number or words) removes one; action=configure changes "
        "enabled, interval_minutes (5-1440) or quiet_hours ('HH:MM-HH:MM', "
        "empty to turn off)."
    ),
    "brief": (
        "Quiet periodic HEARTBEAT.md self-check: status, run now, "
        "add_check, remove_check, configure (enabled/interval/quiet hours)."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": "Which heartbeat operation to run.",
                "enum": ["status", "run", "add_check", "remove_check", "configure"],
            },
            "text": {
                "type": "STRING",
                "description": "For add_check: the standing check to add.",
            },
            "target": {
                "type": "STRING",
                "description": ("For remove_check: the 1-based number from "
                                "status, or words from the check."),
            },
            "enabled": {
                "type": "BOOLEAN",
                "description": "For configure: turn the heartbeat on or off.",
            },
            "interval_minutes": {
                "type": "INTEGER",
                "description": "For configure: minutes between checks (5-1440).",
            },
            "quiet_hours": {
                "type": "STRING",
                "description": ("For configure: quiet window 'HH:MM-HH:MM' "
                                "(e.g. '23:00-07:00'); empty string turns it off."),
            },
        },
        "required": ["action"],
    },
    "handler": heartbeat,
}
