"""core/selfmodel.py — JARVIS's live picture of itself.

WHAT THIS IS
    The model already receives a list of tool declarations. That tells it the
    names of its hands, not what it is right now: which engine is driving it,
    what this machine permits, which services are connected, how much it
    remembers, what is running in the background, and which actions wait for a
    human's explicit approval. This module reads those facts from the live
    system and renders them for three readers:

      * the system prompt (`prompt_block`, injected as `{self_state}`),
      * the `self_status` tool (the model answers "what can you do?" from
        live facts instead of guessing),
      * the `/self` chat command on the desktop and in Telegram.

    Every collector is guarded. A broken store or a missing dependency makes
    that one fact read "unknown" or "not configured"; no function raises.
    Nothing here imports Qt or opens a network connection.
"""
from __future__ import annotations

import ast
import platform
import time
from pathlib import Path

_BASE_DIR = Path(__file__).resolve().parent.parent
_registered: list[dict] = []

# Tools and commands that never act without an explicit human approval through
# core.confirm (desktop banner, phone approval card, Telegram buttons).
PERMISSION_RULES = (
    {"tool": "run_command",
     "what": "running any shell command on this computer"},
    {"tool": "send_message",
     "what": "sending a message, email or file to another person"},
    {"tool": "computer_settings",
     "what": "shutdown, restart or switching WiFi off/on"},
    {"tool": "/code",
     "what": "starting a coding task on a project folder"},
)

# Inline tools declared in main.py's TOOL_DECLARATIONS. Used only when no live
# declaration list has been registered yet (for example a cold `/self` call).
CORE_INLINE_TOOLS = (
    ("system_status", "real-time CPU, RAM, GPU, temperature, uptime and process count"),
    ("screen_process", "capture the screen or webcam frame and look at it"),
    ("close_camera", "close the live camera view"),
    ("manage_monitor", "add, remove or list monitored topics"),
    ("shutdown_jarvis", "end the session and close the assistant"),
    ("save_memory", "save a personal fact to long-term memory"),
    ("recall_memory", "search stored memories locally"),
    ("undo", "take back the last reversible change"),
)

HELP_TEXT = (
    "Self-report — what JARVIS is and can do right now.\n\n"
    "/self — full self-report (identity, tools, permissions, services, live state)\n"
    "/self capabilities — every tool JARVIS can call\n"
    "/self permissions — what needs your explicit approval\n"
    "/self limits — what this machine does and does not allow\n"
    "/self state — one-line live state\n"
    "/self help — this message"
)


def register(declarations) -> None:
    """Remember the live tool declarations main.py built for this session."""
    global _registered
    out: list[dict] = []
    seen: set[str] = set()
    for d in declarations or ():
        try:
            name = d.get("name") if isinstance(d, dict) else getattr(d, "name", "")
            desc = (d.get("description") if isinstance(d, dict)
                    else getattr(d, "description", ""))
        except Exception:
            continue
        name = str(name or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"name": name,
                    "description": " ".join(str(desc or "").split())[:240],
                    "source": "live"})
    _registered = out


def _ast_meta(path: Path, var_name: str) -> tuple[str, str]:
    """(name, description) from a module-level TOOL/PLUGIN dict literal."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return "", ""
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if not (isinstance(tgt, ast.Name) and tgt.id == var_name
                    and isinstance(node.value, ast.Dict)):
                continue
            meta: dict[str, str] = {}
            for k, v in zip(node.value.keys, node.value.values):
                if not isinstance(k, ast.Constant) or not isinstance(k.value, str):
                    continue
                try:
                    val = ast.literal_eval(v)
                except Exception:
                    continue
                if isinstance(val, str):
                    meta[k.value] = val
            return (str(meta.get("name") or "").strip(),
                    " ".join(str(meta.get("description") or "").split()))
    return "", ""


def _scan_dir(folder: Path, var_name: str, source: str, skip: set[str],
              out: list[dict]) -> None:
    try:
        files = sorted(folder.glob("*.py"))
    except Exception:
        return
    for path in files:
        if path.name.startswith("_"):
            continue
        name, desc = _ast_meta(path, var_name)
        if not name or name in skip:
            continue
        skip.add(name)
        out.append({"name": name, "description": desc[:240], "source": source})


def _catalog(declarations=None) -> list[dict]:
    """The current tool catalog: live declarations, registered, or disk scan."""
    if declarations is not None:
        out: list[dict] = []
        seen: set[str] = set()
        for d in declarations or ():
            try:
                name = d.get("name") if isinstance(d, dict) else getattr(d, "name", "")
                desc = (d.get("description") if isinstance(d, dict)
                        else getattr(d, "description", ""))
            except Exception:
                continue
            name = str(name or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            out.append({"name": name,
                        "description": " ".join(str(desc or "").split())[:240],
                        "source": "live"})
        return out
    if _registered:
        return [dict(x) for x in _registered]
    out = [{"name": n, "description": d, "source": "core"}
           for n, d in CORE_INLINE_TOOLS]
    seen = {x["name"] for x in out}
    _scan_dir(_BASE_DIR / "actions", "TOOL", "action", seen, out)
    _scan_dir(_BASE_DIR / "plugins", "PLUGIN", "plugin", seen, out)
    return out


def _safe(fn, default):
    try:
        return fn()
    except Exception:
        return default


def _identity() -> dict:
    def _cfg():
        from memory import config_manager as cfg
        mode = str(cfg.get_provider_mode() or "gemini").strip().lower()
        engine = "Gemini Live" if mode == "gemini" else f"Local {mode}"
        return {
            "assistant_name": str(cfg.get_assistant_name() or "JARVIS"),
            "user_name": str(cfg.get_user_name() or ""),
            "mode": mode,
            "engine": engine,
            "voice": str(cfg.get_voice() or ""),
        }

    ident = _safe(_cfg, {"assistant_name": "JARVIS", "user_name": "",
                         "mode": "gemini", "engine": "Gemini Live",
                         "voice": ""})
    support = _safe(lambda: _platform_facts(), {})
    ident.update(support)
    return ident


def _platform_facts() -> dict:
    plat = f"{platform.system()} {platform.release()}".strip()
    facts = {"platform": plat, "can_control_input": True,
             "can_capture_screen": True, "can_focus_windows": True,
             "platform_notes": []}
    try:
        from core import platform_support
        sup = platform_support.detect()
        facts.update({
            "can_control_input": bool(sup.can_control_input),
            "can_capture_screen": bool(sup.can_capture_screen),
            "can_focus_windows": bool(sup.can_focus_windows),
            "platform_notes": list(sup.notes or []),
        })
    except Exception:
        pass
    return facts


def _integrations() -> dict:
    def _google():
        from memory import config_manager as cfg
        c = cfg.get_google_config()
        if c.get("connected"):
            status = "connected"
        elif c.get("configured"):
            status = "not connected"
        else:
            status = "not configured"
        return {"status": status, "detail": str(c.get("account_email") or "")}

    def _github():
        from memory import config_manager as cfg
        c = cfg.get_github_config()
        return {"status": "connected" if c.get("configured") else "not configured",
                "detail": ""}

    def _telegram():
        from memory import config_manager as cfg
        c = cfg.get_telegram_config()
        return {"status": "configured" if c.get("bot_token") else "not configured",
                "detail": ""}

    def _obsidian():
        from memory import config_manager as cfg
        c = cfg.get_obsidian_config()
        path = str(c.get("vault_path") or "")
        if not path:
            return {"status": "not configured", "detail": ""}
        try:
            exists = Path(path).expanduser().is_dir()
        except Exception:
            exists = False
        return {"status": "connected" if exists else "folder missing",
                "detail": path}

    def _notion():
        from memory import config_manager as cfg
        c = cfg.get_notion_config()
        return {"status": "configured" if c.get("configured") else "not configured",
                "detail": ""}

    blank = {"status": "unknown", "detail": ""}
    return {
        "google": _safe(_google, dict(blank)),
        "github": _safe(_github, dict(blank)),
        "telegram": _safe(_telegram, dict(blank)),
        "obsidian": _safe(_obsidian, dict(blank)),
        "notion": _safe(_notion, dict(blank)),
    }


def _live_state() -> dict:
    state = {"watches": 0, "routines": 0, "tasks": 0, "facts": 0,
             "episodes": 0, "skills": 0, "coding_job": "idle",
             "coding_folder": "", "running": 0}

    def _from_sitrep():
        from core import sitrep
        data = sitrep.gather()
        w = data.get("watches") if isinstance(data.get("watches"), dict) else {}
        r = data.get("routines") if isinstance(data.get("routines"), dict) else {}
        t = data.get("tasks") if isinstance(data.get("tasks"), dict) else {}
        m = data.get("memory") if isinstance(data.get("memory"), dict) else {}
        e = data.get("episodes") if isinstance(data.get("episodes"), dict) else {}
        state["watches"] = int(w.get("active") or 0)
        state["routines"] = int(r.get("enabled") or 0)
        state["tasks"] = int(t.get("active") or 0)
        state["facts"] = int(m.get("facts") or 0)
        state["episodes"] = int(e.get("turns") or 0)

    _safe(_from_sitrep, None)

    def _skills():
        from core import skills
        found, _problems = skills.scan()
        state["skills"] = len(found or {})

    _safe(_skills, None)

    def _coding():
        from core import dispatch
        job = dispatch.status_payload()
        state["coding_job"] = str(job.get("state") or "idle")
        state["coding_folder"] = str(job.get("folder") or "")
        if job.get("running") or job.get("cancelling"):
            state["running"] += 1

    _safe(_coding, None)
    return state


def _limits() -> list[str]:
    out: list[str] = []
    try:
        from core import platform_support
        for line in platform_support.describe_for_model(platform_support.detect()):
            out.append(str(line).lstrip("- ").strip())
    except Exception:
        pass
    out.append("I act on this machine only; other devices are reached only through connected tools.")
    out.append("I see nothing until I call a vision tool, and then only one frame — not a continuous view.")
    out.append("Anything not saved to memory or said in this session is forgotten.")
    return out


def snapshot(declarations=None) -> dict:
    """Every live fact about JARVIS, as plain data. Never raises."""
    tools = _safe(lambda: _catalog(declarations), [])
    return {
        "generated": time.time(),
        "identity": _safe(_identity, {"assistant_name": "JARVIS",
                                      "engine": "unknown", "platform": ""}),
        "tools": tools,
        "tool_count": len(tools),
        "gated": [r["tool"] for r in PERMISSION_RULES],
        "permissions": {"gate": "core.confirm", "rules": [dict(r) for r in PERMISSION_RULES]},
        "integrations": _safe(_integrations, {}),
        "live": _safe(_live_state, {}),
        "limits": _safe(_limits, []),
    }


# ── Rendering ────────────────────────────────────────────────────────────────

def _tool_lines(tools: list[dict], limit: int = 140) -> list[str]:
    lines = []
    for t in tools or []:
        name = str(t.get("name") or "").strip()
        if not name:
            continue
        desc = " ".join(str(t.get("description") or "").split())[:limit]
        lines.append(f"- {name}: {desc}" if desc else f"- {name}")
    return lines


def _integrations_line(integrations: dict) -> str:
    names = (("google", "Google"), ("github", "GitHub"),
             ("telegram", "Telegram"), ("obsidian", "Obsidian"),
             ("notion", "Notion"))
    bits = []
    for key, label in names:
        info = integrations.get(key) if isinstance(integrations, dict) else {}
        info = info if isinstance(info, dict) else {}
        status = str(info.get("status") or "unknown")
        detail = str(info.get("detail") or "")
        bits.append(f"{label}: {status}" + (f" ({detail})" if detail and status != "not configured" else ""))
    return " · ".join(bits)


def _live_line(live: dict) -> str:
    live = live if isinstance(live, dict) else {}
    job = str(live.get("coding_job") or "idle")
    job_bit = f"coding job {job}"
    if live.get("coding_folder"):
        job_bit += f" on '{live['coding_folder']}'"
    return (f"{int(live.get('watches') or 0)} watches armed · "
            f"{int(live.get('routines') or 0)} routines enabled · "
            f"{int(live.get('tasks') or 0)} background tasks · "
            f"{int(live.get('facts') or 0)} facts remembered · "
            f"{int(live.get('episodes') or 0)} conversation turns · "
            f"{job_bit}")


def _yes_no(value) -> str:
    return "yes" if value else "no"


def capabilities_text(declarations=None) -> str:
    """Every tool with its short description."""
    try:
        snap = snapshot(declarations)
        tools = snap.get("tools") or []
        if not tools:
            return "No tools are available right now."
        lines = [f"JARVIS can call {len(tools)} tool(s):"]
        lines += _tool_lines(tools)
        return "\n".join(lines)
    except Exception as e:
        return f"Capability list is unavailable right now ({type(e).__name__})."


def permissions_text() -> str:
    """The explicit-permission rules, in plain words."""
    try:
        lines = ["Explicit permission is required before these actions can happen:"]
        for rule in PERMISSION_RULES:
            lines.append(f"- {rule['tool']} — {rule['what']}")
        lines += [
            "",
            "When one is requested, a confirmation appears on the desktop HUD, "
            "the phone dashboard and Telegram with Approve / Deny buttons. "
            "Nothing runs until a human approves it, and it expires after 10 minutes.",
            "Reversible actions run at once and can be taken back with the undo tool.",
        ]
        return "\n".join(lines)
    except Exception as e:
        return f"Permission list is unavailable right now ({type(e).__name__})."


def limits_text(declarations=None) -> str:
    try:
        snap = snapshot(declarations)
        lines = ["What is out of reach right now:"]
        lines += [f"- {line}" for line in snap.get("limits") or []]
        notes = (snap.get("identity") or {}).get("platform_notes") or []
        for note in notes:
            lines.append(f"- {note}")
        return "\n".join(lines)
    except Exception as e:
        return f"Limits are unavailable right now ({type(e).__name__})."


def state_text(declarations=None) -> str:
    """One compact line describing the live state."""
    try:
        snap = snapshot(declarations)
        ident = snap.get("identity") or {}
        name = str(ident.get("assistant_name") or "JARVIS")
        engine = str(ident.get("engine") or "unknown")
        voice = str(ident.get("voice") or "")
        plat = str(ident.get("platform") or "")
        bits = [f"{name} · {engine}" + (f" · voice {voice}" if voice else "")]
        if plat:
            bits.append(plat)
        bits.append("input: " + _yes_no(ident.get("can_control_input"))
                    + " · screen: " + _yes_no(ident.get("can_capture_screen"))
                    + " · focus: " + _yes_no(ident.get("can_focus_windows")))
        bits.append(f"{snap.get('tool_count', 0)} tools · "
                    f"{int((snap.get('live') or {}).get('skills') or 0)} skills")
        bits.append(_live_line(snap.get("live") or {}))
        return " · ".join(bits)
    except Exception as e:
        return f"Live state is unavailable right now ({type(e).__name__})."


def report(declarations=None) -> str:
    """The full self-report."""
    try:
        snap = snapshot(declarations)
        ident = snap.get("identity") or {}
        name = str(ident.get("assistant_name") or "JARVIS")
        user = str(ident.get("user_name") or "")
        lines = [f"{name} self-report"]
        lines.append(f"Name: {name}" + (f" · user: {user}" if user else "")
                     + f" · engine: {ident.get('engine') or 'unknown'}"
                     + (f" · voice: {ident.get('voice')}" if ident.get("voice") else ""))
        lines.append(
            f"Platform: {ident.get('platform') or 'unknown'} — "
            f"drive input: {_yes_no(ident.get('can_control_input'))}, "
            f"capture screen: {_yes_no(ident.get('can_capture_screen'))}, "
            f"focus windows: {_yes_no(ident.get('can_focus_windows'))}")
        lines.append("")
        lines.append(f"What I can do ({snap.get('tool_count', 0)} tools):")
        lines += _tool_lines(snap.get("tools") or [], limit=110)
        lines.append("")
        lines.append("What needs your explicit permission:")
        for rule in PERMISSION_RULES:
            lines.append(f"- {rule['tool']} — {rule['what']}")
        lines.append("")
        lines.append("Services: " + _integrations_line(snap.get("integrations") or {}))
        lines.append("Live state: " + _live_line(snap.get("live") or {}))
        lines.append("")
        lines.append("Limits:")
        for limit in snap.get("limits") or []:
            lines.append(f"- {limit}")
        return "\n".join(lines)
    except Exception as e:
        return f"Self-report is unavailable right now ({type(e).__name__})."


def prompt_block(declarations=None) -> str:
    """Compact live facts injected into the system prompt as `{self_state}`."""
    try:
        snap = snapshot(declarations)
        ident = snap.get("identity") or {}
        name = str(ident.get("assistant_name") or "JARVIS")
        gated = ", ".join(str(r["tool"]) for r in PERMISSION_RULES)
        lines = [
            f"You are {name}, running on {ident.get('engine') or 'an unknown engine'}"
            + (f" with voice {ident['voice']}" if ident.get("voice") else "")
            + f" on {ident.get('platform') or 'this computer'}.",
            f"Tools available: {snap.get('tool_count', 0)}. Known skills: "
            f"{int((snap.get('live') or {}).get('skills') or 0)}.",
            f"This machine lets you: drive input {_yes_no(ident.get('can_control_input'))}, "
            f"capture screen {_yes_no(ident.get('can_capture_screen'))}, "
            f"focus windows {_yes_no(ident.get('can_focus_windows'))}.",
            "Services: " + _integrations_line(snap.get("integrations") or {}) + ".",
            "Live: " + _live_line(snap.get("live") or {}) + ".",
            "Explicit approval is required before these can run: " + gated + ". "
            "They wait for the user's Approve on the desktop, phone or Telegram; "
            "never say one is done until its result comes back.",
            "If a request has no direct tool, use run_command (it asks for the "
            "user's approval) instead of refusing — install software, run scripts, "
            "use CLIs, query or change the machine.",
            "Limits: " + "; ".join(str(x) for x in (snap.get("limits") or [])[:6]),
            "self_status answers questions about these facts.",
        ]
        text = "\n".join(lines)
        if len(text) > 2400:
            text = text[:2390].rstrip() + "\n…"
        return text
    except Exception as e:
        return (f"Live self-state is unavailable ({type(e).__name__}). "
                "Explicit approval through the confirmation card is still required "
                "for run_command, send_message, shutdown/restart/WiFi and /code.")


# ── /self command ────────────────────────────────────────────────────────────

def command(text: str) -> dict | None:
    """Handle /self. Returns None for any other text. Never raises."""
    try:
        raw = str(text or "").strip()
        if not raw.startswith("/"):
            return None
        parts = raw.split(None, 1)
        cmd = parts[0].split("@", 1)[0].casefold()
        if cmd != "/self":
            return None
        rest = parts[1].strip().casefold() if len(parts) > 1 else ""
        if rest in ("help", "?"):
            return {"kind": "reply", "text": HELP_TEXT}
        if rest in ("capabilities", "capability", "tools", "abilities"):
            return {"kind": "reply", "text": capabilities_text()}
        if rest in ("permissions", "permission", "approval", "approvals"):
            return {"kind": "reply", "text": permissions_text()}
        if rest in ("limits", "limit"):
            return {"kind": "reply", "text": limits_text()}
        if rest in ("state", "status"):
            return {"kind": "reply", "text": state_text()}
        return {"kind": "reply", "text": report()}
    except Exception as e:
        return {"kind": "reply", "text": f"Self-report is unavailable right now ({type(e).__name__})."}
