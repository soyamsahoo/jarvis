"""actions/terminal.py — run any shell command on this machine, with approval.

WHY THIS EXISTS
    The other tools cover named jobs (files, apps, browser, code). A request
    that fits none of them — install a package, run a script, use git or ffmpeg,
    inspect a service, batch-rename files — used to end at "I cannot do that".
    One general command runner turns those into work that can be done.

THE GATE
    A shell command can do anything the user can do, so it never runs without
    an explicit yes. `core/confirm.py` puts the exact command, the working
    folder and the shell on the desktop banner, the phone dashboard and
    Telegram. The model cannot approve its own request. Only after a human
    presses Approve does `_execute` run, on the confirm worker thread.

NEVER RAISES: every path returns a short string for the model.
"""
from __future__ import annotations

import os
import platform
import subprocess
import time
from pathlib import Path

from core import audit, confirm, outcome

MAX_COMMAND_CHARS = 2000
MAX_OUTPUT_CHARS = 6000
DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 300
_SHELLS = ("auto", "powershell", "cmd", "bash", "sh")
_IS_WINDOWS = platform.system() == "Windows"


def _one_line(text: str, limit: int = 120) -> str:
    return " ".join(str(text or "").split())[:limit]


def _build_argv(command: str, shell: str) -> tuple[list[str], str]:
    """(argv, label) for a command and shell name. Empty argv = unavailable."""
    sh = str(shell or "auto").strip().lower()
    if sh == "auto":
        sh = "powershell" if _IS_WINDOWS else "sh"
    if sh == "powershell":
        exe = "powershell" if _IS_WINDOWS else "pwsh"
        return [exe, "-NoProfile", "-NonInteractive", "-Command", command], "PowerShell"
    if sh == "cmd":
        if not _IS_WINDOWS:
            return [], ""
        return ["cmd", "/c", command], "cmd"
    if sh == "bash":
        return ["bash", "-lc", command], "bash"
    if sh == "sh":
        if _IS_WINDOWS:
            return ["sh", "-lc", command], "sh"
        return ["/bin/sh", "-lc", command], "sh"
    return [], ""


def _bounded(text, limit: int = MAX_OUTPUT_CHARS) -> str:
    body = str(text or "").strip()
    if len(body) > limit:
        return body[:limit].rstrip() + "\n…(output truncated)"
    return body


def _format_result(code, out: str, err: str, timed_out: bool, timeout: int) -> str:
    if timed_out:
        lines = [f"Timed out after {timeout}s — the command was stopped."]
    else:
        lines = [f"Exit code: {code}"]
    if out:
        lines.append("Output:\n" + _bounded(out))
    if err:
        lines.append("Stderr:\n" + _bounded(err))
    if not out and not err and not timed_out:
        lines.append("(no output)")
    return _bounded("\n".join(lines))


def _run(argv: list[str], cwd: str, timeout: int, command: str) -> dict:
    """Run one command. Returns a plain dict; never raises."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            argv, cwd=cwd or None, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout,
        )
        return {
            "ok": proc.returncode == 0,
            "code": proc.returncode,
            "out": proc.stdout or "",
            "err": proc.stderr or "",
            "timed_out": False,
            "ms": (time.monotonic() - started) * 1000,
        }
    except subprocess.TimeoutExpired as e:
        out = e.stdout if isinstance(e.stdout, str) else ""
        err = e.stderr if isinstance(e.stderr, str) else ""
        return {"ok": False, "code": None, "out": out, "err": err,
                "timed_out": True, "ms": (time.monotonic() - started) * 1000}
    except FileNotFoundError:
        return {"ok": False, "code": None, "out": "", "timed_out": False,
                "err": f"Shell not found: {argv[0] if argv else '?'}",
                "ms": (time.monotonic() - started) * 1000}
    except Exception as e:
        return {"ok": False, "code": None, "out": "", "timed_out": False,
                "err": str(e), "ms": (time.monotonic() - started) * 1000}


def _execute(command: str, argv: list[str], label: str, cwd: str,
             timeout: int) -> str:
    """Run an approved command, record it in the audit log, return the result."""
    res = _run(argv, cwd, timeout, command)
    text = _format_result(res.get("code"), res.get("out", ""), res.get("err", ""),
                          bool(res.get("timed_out")), timeout)
    status = "ok" if res.get("ok") else "error"
    detail = f"{label} · exit={res.get('code')} · {res.get('ms', 0):.0f}ms"
    if cwd:
        detail += f" · cwd={cwd}"
    if res.get("timed_out"):
        detail += " · timed out"
    try:
        audit.record("terminal", name=_one_line(command, 80), detail=detail[:300],
                     status=status, duration_ms=float(res.get("ms", 0) or 0))
    except Exception:
        pass
    print(f"[Terminal] {status}: {_one_line(command, 80)} (exit {res.get('code')})")
    return text


def terminal(parameters: dict, player=None) -> str:
    try:
        p = parameters if isinstance(parameters, dict) else {}
        raw_command = p.get("command") if p.get("command") is not None else p.get("cmd")
        if not isinstance(raw_command, str) or not raw_command.strip():
            return outcome.failed("run_command", "no command was given")
        command = raw_command.strip()
        if len(command) > MAX_COMMAND_CHARS:
            return outcome.failed(
                "run_command",
                f"the command is too long (limit {MAX_COMMAND_CHARS} characters)")
        raw_shell = str(p.get("shell") or "auto").strip().lower()
        if raw_shell not in _SHELLS:
            return outcome.failed(
                "run_command",
                "unknown shell — use auto, powershell, cmd, bash or sh")
        argv, label = _build_argv(command, raw_shell)
        if not argv:
            return outcome.failed(
                "run_command", f"the '{raw_shell}' shell is not available on this computer")

        raw_cwd = str(p.get("cwd") or p.get("directory") or "").strip()
        cwd = ""
        if raw_cwd:
            try:
                path = Path(os.path.expanduser(os.path.expandvars(raw_cwd)))
                if not path.is_absolute():
                    path = Path.home() / path
                path = path.resolve()
            except (OSError, ValueError):
                return outcome.failed("run_command", "the working folder path is not valid")
            if not path.is_dir():
                return outcome.failed(
                    "run_command",
                    f"the working folder does not exist: {raw_cwd}")
            cwd = str(path)

        try:
            timeout = int(float(p.get("timeout") or DEFAULT_TIMEOUT))
        except (TypeError, ValueError):
            timeout = DEFAULT_TIMEOUT
        timeout = max(1, min(MAX_TIMEOUT, timeout))

        pending = ""
        try:
            pending = confirm.pending_title()
        except Exception:
            pending = ""
        if pending:
            return outcome.ask(
                "run_command",
                f"another confirmation is already waiting ({pending}) — answer that one first",
                command=_one_line(command, 80))

        title = "Run command: " + _one_line(command, 70)
        detail = (f"Command ({label}):\n{command[:900]}\n\n"
                  f"Working folder: {cwd or 'the JARVIS folder'}\n"
                  f"Timeout: {timeout}s.\n"
                  "This command runs on your computer. Nothing runs until you approve.")
        answer = confirm.request(
            "run_command", title, detail,
            lambda: _execute(command, argv, label, cwd, timeout))
        return str(answer)
    except Exception as e:
        return outcome.failed(
            "run_command", f"the command runner failed before asking: {type(e).__name__}")


# ── Tool declaration (auto-discovered by core/action_loader.py) ──────────────
TOOL = {
    "name": "run_command",
    "description": (
        "Runs any shell command or script on this computer after the user "
        "explicitly approves it. Use this for anything the other tools do not "
        "cover directly: installing or updating software, running Python or "
        "other scripts, git, ffmpeg, file batches, checking services or "
        "system settings. Every command puts a confirmation card on the "
        "desktop, phone and Telegram with the exact command; nothing runs "
        "until a human presses Approve. The result returns exit code, output "
        "and any error. Read it: a pending confirmation is NOT done. "
        "Do not try to bypass the approval, and do not retry a denied command."
    ),
    "brief": (
        "Runs any shell command on this computer after the user approves it. "
        "Use for anything no other tool covers (installing software, scripts, "
        "git, system tasks). Needs explicit approval every time."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "command": {
                "type": "STRING",
                "description": "The exact shell command to run",
            },
            "cwd": {
                "type": "STRING",
                "description": "Optional working folder; '~' works. Default: the JARVIS folder",
            },
            "shell": {
                "type": "STRING",
                "description": "auto (default) | powershell | cmd | bash | sh",
            },
            "timeout": {
                "type": "INTEGER",
                "description": "Seconds to wait before stopping the command (1-300, default 60)",
            },
        },
        "required": ["command"],
    },
    "handler": terminal,
}
