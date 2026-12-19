"""core/dispatch.py — send a coding task from the phone to the workstation.

WHAT THIS IS
    A `/code` command for the phone dashboard, Telegram and desktop typing:

        /code <folder> <what to change>   ask to run a coding task on a folder
        /code status                      what the coding agent is doing / did
        /code folders                     project folders that may be targeted
        /code help                        usage

    Nothing runs until a human approves. The request goes through
    `core/confirm.py`, so it appears as a CONFIRM banner on the desktop, an
    approval card on the phone dashboard, and inline Approve/Deny buttons in
    Telegram. On approval the existing `actions/dev_agent.py` folder job runs
    on a background thread; its result is sent back to the chat that asked
    (`notify`) and shown on the desktop HUD when available.

SAFETY
    * Only folders inside the configured roots (`code_dispatch_roots`, see
      `memory/config_manager.py`) may be targeted. Paths are resolved and
      confined; traversal, home/drive/system folders and dev_agent's own
      refusals are rejected before an approval is even requested.
    * One coding job at a time; a second request is refused while one runs.
    * One approval slot: if another approval is already waiting, the request
      is refused instead of replacing it.
    * Every request/start/finish is recorded in the audit log (`dispatch`).

NEVER RAISES: `command()` catches everything and returns a reply dict.
"""
from __future__ import annotations

import os
import re
import time
from pathlib import Path

from core import audit, confirm
from memory import config_manager

MAX_FOLDER_CHARS = 400
MAX_INSTRUCTION_CHARS = 1200
MAX_RESULT_CHARS = 1500
MAX_LIST = 20

_PROJECT_MARKERS = (".git", "AGENTS.md", "CLAUDE.md", "pyproject.toml",
                    "package.json", "requirements.txt", "Cargo.toml", "go.mod")
_SKIP_CHILDREN = {"node_modules", "__pycache__", ".venv", "venv", "dist", "build"}

HELP_TEXT = (
    "Code dispatch — send a coding task from your phone to this workstation.\n\n"
    "/code <folder> <what to change> — ask to run a coding task on a project folder\n"
    "/code status — progress of the running coding job (or the last one)\n"
    "/code cancel — stop the running coding job at the next safe step\n"
    "/code folders — project folders that may be targeted\n"
    "/code help — this message\n\n"
    "Every task waits for your approval (phone, desktop or Telegram buttons) "
    "before any file is changed. Quote a folder path that contains spaces. "
    "The result is sent back to this chat when the job finishes."
)

_player = None


def set_player(player) -> None:
    """Remember the HUD facade so approved jobs can log there too."""
    global _player
    _player = player


def _get_player():
    return _player


def _notify(notify, text: str) -> None:
    if notify is None:
        return
    try:
        notify(str(text))
    except Exception as e:
        print(f"[Dispatch] notify failed: {type(e).__name__}")


def _hud(player, title: str, text: str) -> None:
    if player is None:
        return
    try:
        player.write_log("SYS: " + " ".join(str(text).split())[:400])
    except Exception:
        pass
    try:
        player.show_content(title, str(text))
    except Exception:
        pass


def _audit(name: str, detail: str, status: str = "ok") -> None:
    try:
        audit.record("dispatch", name=name[:80], detail=detail[:300], status=status)
    except Exception:
        pass


# ── Allowed roots and folder resolution ─────────────────────────────────────

def roots() -> list[Path]:
    """Existing configured roots, resolved and de-duplicated."""
    out: list[Path] = []
    seen: set[str] = set()
    try:
        conf = config_manager.get_code_dispatch_config()
    except Exception:
        conf = {"roots": []}
    for raw in conf.get("roots") or []:
        try:
            p = Path(os.path.expandvars(str(raw))).expanduser().resolve()
        except (OSError, ValueError):
            continue
        if not p.is_dir():
            continue
        key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        out.append(p)
    return out


def _inside_roots(path: Path) -> bool:
    for root in roots():
        if path == root:
            return True
        try:
            path.relative_to(root)
            return True
        except ValueError:
            continue
    return False


def _looks_like_project(folder: Path) -> bool:
    for marker in _PROJECT_MARKERS:
        try:
            if (folder / marker).exists():
                return True
        except OSError:
            continue
    return False


def list_folders(limit: int = MAX_LIST) -> list[dict]:
    """Project folders under the allowed roots (roots that are projects too)."""
    rows: list[dict] = []
    seen: set[str] = set()

    def add(path: Path) -> None:
        key = os.path.normcase(str(path))
        if key in seen:
            return
        seen.add(key)
        rows.append({"name": path.name, "path": str(path)})

    for root in roots():
        if _looks_like_project(root):
            add(root)
        try:
            children = sorted(root.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            continue
        for child in children:
            if len(rows) >= max(1, int(limit)):
                return rows
            if child.name.startswith(".") or child.name in _SKIP_CHILDREN:
                continue
            try:
                if not child.is_dir():
                    continue
                add(child.resolve())
            except OSError:
                continue
    return rows


def resolve_folder(raw) -> tuple[Path | None, str]:
    """Resolve a folder name/path inside the allowed roots. (path, error)."""
    text = str(raw or "").replace("\x00", "").strip().strip('"').strip("'")
    if not text:
        return None, "Which project folder? Use /code folders to see the list."
    if len(text) > MAX_FOLDER_CHARS:
        return None, "That folder path is too long."
    if ".." in Path(text.replace("\\", "/")).parts:
        return None, "Folder paths must not contain '..'."

    candidates: list[Path] = []
    expanded = Path(os.path.expandvars(text)).expanduser()
    is_abs = expanded.is_absolute() or bool(re.match(r"^[A-Za-z]:", text))
    if is_abs:
        candidates.append(expanded)
    else:
        for root in roots():
            direct = root / text
            try:
                if direct.is_dir():
                    candidates.append(direct)
                    continue
            except OSError:
                pass
            try:
                for child in root.iterdir():
                    if child.is_dir() and child.name.casefold() == text.casefold():
                        candidates.append(child)
                        break
            except OSError:
                continue

    if not candidates:
        return None, (f"No project folder named '{text[:80]}' was found under the "
                      "allowed roots. Use /code folders to see what is available.")

    for cand in candidates:
        try:
            resolved = cand.resolve()
        except OSError:
            continue
        if not resolved.is_dir():
            continue
        if not _inside_roots(resolved):
            return None, ("That folder is outside the allowed project roots. "
                          "Add it to code_dispatch_roots in the settings to allow it.")
        try:
            from actions import dev_agent
            why = dev_agent._refusal(resolved)
        except Exception:
            why = ""
        if why:
            return None, why
        return resolved, ""
    return None, "That folder could not be resolved to a project folder."


# ── Formatting ──────────────────────────────────────────────────────────────

def _format_folders() -> str:
    rows = list_folders()
    root_list = roots()
    if not rows:
        if not root_list:
            return ("No allowed project roots exist on this machine. Set "
                    "code_dispatch_roots in config/api_keys.json.")
        lines = ["No project folders found under the allowed roots:"]
        lines += [f"- {r}" for r in root_list[:10]]
        return "\n".join(lines)
    lines = [f"Project folders you can target ({len(rows)}):"]
    for row in rows:
        lines.append(f"- {row['name']} — {row['path']}")
    lines.append("Send: /code <folder> <what to change>")
    return "\n".join(lines)


def status_payload() -> dict:
    """Structured job status plus the exact text `/code status` shows.

    Used by the phone dashboard card and by `command("/code status")` so both
    surfaces read the same `dev_agent` snapshot and render the same words.
    Never raises.
    """
    try:
        from actions import dev_agent
        snap = dev_agent.job_snapshot()
        busy = bool(dev_agent.is_busy())
        cancelling = bool(dev_agent.is_cancelling())
        available = True
    except Exception:
        snap, busy, cancelling, available = {}, False, False, False
    if not isinstance(snap, dict):
        snap = {}
    if not snap:
        text = ("No coding job has run in this session." if available
                else "The coding agent is unavailable right now.")
        return {"available": available, "has_job": False, "running": False,
                "cancelling": False,
                "state": "idle" if available else "unavailable",
                "folder": "", "model": "", "request": "", "elapsed": 0,
                "files_done": 0, "files_total": 0, "files_failed": 0,
                "summary": "", "steps": [], "result": "", "text": text}

    started = float(snap.get("started") or time.time())
    finished = snap.get("finished")
    took = max(0.0, float(finished or time.time()) - started)
    running = busy and finished is None
    cancelling_now = cancelling and finished is None
    state = "running" if running else str(snap.get("status") or "unknown")
    if cancelling_now:
        state = "cancelling"

    files = snap.get("files") if isinstance(snap.get("files"), dict) else {}
    done = sum(1 for f in files.values()
               if isinstance(f, dict) and f.get("state") == "done")
    failed = sum(1 for f in files.values()
                 if isinstance(f, dict) and f.get("state") in ("failed", "broken"))
    steps = snap.get("steps") if isinstance(snap.get("steps"), list) else []
    recent: list[list] = []
    for item in steps[-5:]:
        try:
            at, msg = item[0], item[1]
        except (TypeError, IndexError, KeyError):
            continue
        recent.append([at, str(msg)[:160]])

    lines = [f"Coding job on '{snap.get('folder') or '?'}' — {state} ({took:.0f}s)"]
    if snap.get("model"):
        lines.append("Model: " + str(snap.get("model"))[:80])
    if snap.get("request"):
        lines.append("Request: " + str(snap.get("request"))[:200])
    if files:
        line = f"Progress: {done}/{len(files)} file(s) done"
        if failed:
            line += f", {failed} need a look"
        lines.append(line)
        for rel, info in list(files.items())[:10]:
            info = info if isinstance(info, dict) else {}
            bit = f"- {rel}: {info.get('state') or '?'}"
            if info.get("action"):
                bit += f" ({info.get('action')})"
            lines.append(bit)
        if len(files) > 10:
            lines.append(f"- …and {len(files) - 10} more file(s)")
    if snap.get("summary"):
        lines.append("Plan: " + str(snap["summary"])[:300])
    if recent:
        lines.append("Recent steps:")
        for at, msg in recent:
            lines.append(f"  [{at}s] {msg}")
    if snap.get("result"):
        lines.append("Result: " + str(snap["result"])[:MAX_RESULT_CHARS])

    return {
        "available": available,
        "has_job": True,
        "running": running,
        "cancelling": cancelling_now,
        "state": state,
        "folder": str(snap.get("folder") or ""),
        "model": str(snap.get("model") or ""),
        "request": str(snap.get("request") or ""),
        "elapsed": int(took),
        "files_done": done,
        "files_total": len(files),
        "files_failed": failed,
        "summary": str(snap.get("summary") or ""),
        "steps": recent,
        "result": str(snap.get("result") or "")[:MAX_RESULT_CHARS],
        "text": "\n".join(lines),
    }


def _format_status() -> str:
    return status_payload().get("text", "No coding job has run in this session.")


def _cancel_running() -> str:
    try:
        from actions import dev_agent
    except Exception:
        return "The coding agent is unavailable right now."
    name = ""
    try:
        if dev_agent.is_busy():
            name = dev_agent.busy_name() or "the current folder"
        cancelled = dev_agent.cancel_job()
    except Exception as e:
        return f"Could not cancel the coding job: {type(e).__name__}."
    if not cancelled:
        return "No coding job is running right now. Use /code status to see the last job."
    _audit(name, "cancel requested", "ok")
    return (f"Cancelling the coding job on '{name}'. It will stop at the next safe "
            "step — a model call already in progress may take a moment. Use "
            "/code status to check.")


def _parse_target(rest: str) -> tuple[str, str]:
    """Split '<folder> <instruction>', allowing a quoted folder with spaces."""
    rest = str(rest or "").strip()
    if not rest:
        return "", ""
    if rest[0] in ("'", '"'):
        quote = rest[0]
        end = rest.find(quote, 1)
        if end > 0:
            return rest[1:end].strip(), rest[end + 1:].strip()
        return rest[1:].strip(), ""
    folder, _, instruction = rest.partition(" ")
    return folder.strip(), instruction.strip()


# ── Command ─────────────────────────────────────────────────────────────────

def command(text: str, notify=None, player=None) -> dict | None:
    """Handle /code (and aliases). Returns None or {'kind': 'reply', 'text': ...}."""
    try:
        raw = str(text or "").strip()
        if not raw.startswith("/"):
            return None
        parts = raw.split(None, 1)
        cmd = parts[0].split("@", 1)[0].casefold()
        if cmd not in ("/code", "/dev", "/dispatch"):
            return None
        rest = parts[1].strip() if len(parts) > 1 else ""
        low = rest.casefold()
        if not rest or low in ("help", "?"):
            return {"kind": "reply", "text": HELP_TEXT}
        if low in ("status", "job"):
            return {"kind": "reply", "text": _format_status()}
        if low in ("folders", "projects", "list", "roots"):
            return {"kind": "reply", "text": _format_folders()}
        if low in ("cancel", "stop", "abort"):
            return {"kind": "reply", "text": _cancel_running()}

        folder_raw, instruction = _parse_target(rest)
        if not folder_raw:
            return {"kind": "reply", "text": HELP_TEXT}
        if not instruction:
            return {"kind": "reply",
                    "text": "Say what to change: /code <folder> <what to change>"}
        if len(instruction) > MAX_INSTRUCTION_CHARS:
            instruction = instruction[:MAX_INSTRUCTION_CHARS].rstrip() + "…"

        folder, why = resolve_folder(folder_raw)
        if folder is None:
            return {"kind": "reply", "text": why}

        try:
            from actions import dev_agent
            if dev_agent.is_busy():
                name = dev_agent.busy_name() or "another folder"
                return {"kind": "reply",
                        "text": f"The coding agent is still working on '{name}'. "
                                "One job at a time — try again when it finishes."}
        except Exception:
            pass

        try:
            pending = confirm.pending_title()
        except Exception:
            pending = ""
        if pending:
            return {"kind": "reply",
                    "text": f"Another approval is already waiting ({pending}). "
                            "Answer that one first."}

        hud_player = player if player is not None else _get_player()

        def _run_approved() -> str:
            try:
                from actions import dev_agent
            except Exception as e:
                _notify(notify, f"Coding task on '{folder.name}' could not start: "
                                f"{type(e).__name__}")
                return "coding agent unavailable"

            def _done(result) -> None:
                body = str(result or "Done.").strip()
                if len(body) > MAX_RESULT_CHARS:
                    body = body[:MAX_RESULT_CHARS].rstrip() + "…"
                if body.lower().startswith("cancelled"):
                    message = f"Coding task cancelled on '{folder.name}':\n{body}"
                else:
                    message = f"Coding task finished on '{folder.name}':\n{body}"
                _notify(notify, message)
                _hud(hud_player, f"Code Dispatch — {folder.name}", message)
                _audit(folder.name, "finished", "ok")

            try:
                started = dev_agent._start_improve(
                    str(folder), instruction, player=hud_player, on_done=_done)
            except Exception as e:
                message = (f"Coding task on '{folder.name}' could not start: "
                           f"{type(e).__name__}: {str(e)[:200]}")
                _notify(notify, message)
                _audit(folder.name, "start failed", "error")
                return "failed to start"
            if not str(started).startswith("[STARTED]"):
                _notify(notify, str(started)[:600])
                _audit(folder.name, "refused", "error")
                return str(started)[:200]
            _notify(notify, f"Approved. Coding task started on '{folder.name}'. "
                            "I will send the result here when it finishes.")
            _hud(hud_player, f"Code Dispatch — {folder.name}",
                 f"Started coding task on '{folder.name}':\n{instruction}")
            _audit(folder.name, "started", "ok")
            return f"Started coding task on '{folder.name}'."

        title = f"Code task: {folder.name}"
        detail = (f"Folder: {folder}\nRequest: {instruction}\n\n"
                  "The coding agent will edit files in this folder. "
                  "Approve to start.")
        answer = confirm.request("code_dispatch", title, detail, _run_approved)
        _audit(folder.name, "approval requested", "pending")
        if not str(answer).startswith("[CONFIRMATION_PENDING]"):
            return {"kind": "reply", "text": str(answer)[:600]}
        return {"kind": "reply",
                "text": f"Approval requested for a coding task on '{folder.name}'. "
                        "Approve it on your phone or desktop to start."}
    except Exception as e:
        return {"kind": "reply",
                "text": f"Code dispatch is unavailable right now ({type(e).__name__})."}
