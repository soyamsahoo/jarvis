"""actions/terminal.py — general command runner behind the approval gate.

No real risky command is run: one test approves a harmless `echo`, the rest
patch `_execute` or the confirm callbacks. Covers validation before asking,
the approval card shape, approve/deny behaviour, audit trail, stacking refusal,
shell selection, timeout/output formatting and the never-raise contract.
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from actions import terminal as term
from core import audit, confirm


class _TerminalCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-terminal-test-")
        self.root = Path(self._tmp.name)
        self._old = (
            audit._AUDIT_DIR,
            confirm._show_cb, confirm._hide_cb, confirm._log_cb,
            confirm._listener, confirm.TIMEOUT_SECONDS,
        )
        audit._AUDIT_DIR = self.root / "audit"
        audit.clear()
        with confirm._lock:
            confirm._pending = None
            confirm._cancel_timer_locked()
        self.shown: list[tuple[str, str]] = []
        self.logs: list[str] = []
        confirm.bind(lambda t, d: self.shown.append((t, d)),
                     lambda: None, self.logs.append)
        confirm.set_listener(None)
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        with confirm._lock:
            confirm._pending = None
            confirm._cancel_timer_locked()
        audit.clear()
        (audit._AUDIT_DIR, confirm._show_cb, confirm._hide_cb,
         confirm._log_cb, confirm._listener, confirm.TIMEOUT_SECONDS) = self._old
        self._tmp.cleanup()

    def _approve(self, accept: bool = True) -> str:
        pending = confirm.pending()
        self.assertTrue(pending, "no approval request was posted")
        return confirm.resolve(accept, pending[0]["id"], source="desktop")


class TerminalGatingTests(_TerminalCase):
    def test_empty_command_fails_without_asking(self) -> None:
        for params in ({}, None, {"command": "   "}, {"command": 42}):
            out = term.terminal(params)
            self.assertTrue(out.startswith("status=failed"), out)
        self.assertEqual(confirm.pending(), [])
        self.assertEqual(self.shown, [])

    def test_invalid_shell_long_command_and_bad_cwd_fail_before_asking(self) -> None:
        out = term.terminal({"command": "echo hi", "shell": "fish"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("unknown shell", out)
        out = term.terminal({"command": "x" * (term.MAX_COMMAND_CHARS + 1)})
        self.assertTrue(out.startswith("status=failed"))
        out = term.terminal({"command": "echo hi",
                             "cwd": str(self.root / "missing-folder")})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("does not exist", out)
        self.assertEqual(confirm.pending(), [])

    def test_request_is_posted_and_nothing_runs_before_approval(self) -> None:
        with mock.patch.object(term, "_execute") as execute:
            out = term.terminal({"command": "echo hello-approval",
                                 "timeout": 999})
            self.assertTrue(out.startswith("[CONFIRMATION_PENDING]"))
            execute.assert_not_called()
            pending = confirm.pending()
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["key"], "run_command")
            self.assertIn("Run command: echo hello-approval", pending[0]["title"])
            detail = pending[0]["detail"]
            self.assertIn("echo hello-approval", detail)
            self.assertIn("Timeout: 300s", detail)
            self.assertTrue(self.shown, "desktop banner was not shown")

    def test_denied_command_never_runs(self) -> None:
        with mock.patch.object(term, "_execute") as execute:
            term.terminal({"command": "echo never"})
            self.assertEqual(self._approve(accept=False), "denied")
            time.sleep(0.1)
            execute.assert_not_called()
        self.assertEqual(confirm.pending(), [])

    def test_stacked_approval_is_refused_not_replaced(self) -> None:
        confirm.request("other", "Something else", "detail", lambda: "no")
        out = term.terminal({"command": "echo hi"})
        self.assertTrue(out.startswith("status=ask"), out)
        self.assertEqual(confirm.pending()[0]["title"], "Something else")

    def test_no_interface_bound_refuses(self) -> None:
        confirm.bind(None, None, None)
        with mock.patch.object(term, "_execute") as execute:
            out = term.terminal({"command": "echo hi"})
            self.assertIn("cannot confirm", out.lower())
            execute.assert_not_called()
        self.assertEqual(confirm.pending(), [])

    def test_approved_command_runs_and_is_audited(self) -> None:
        out = term.terminal({"command": "echo hello-self-test"})
        self.assertTrue(out.startswith("[CONFIRMATION_PENDING]"))
        self.assertEqual(self._approve(accept=True), "approved")
        end = time.monotonic() + 6.0
        entry = None
        while time.monotonic() < end:
            rows = [e for e in audit.recent(10) if e.get("kind") == "terminal"]
            if rows:
                entry = rows[0]
                break
            time.sleep(0.05)
        self.assertIsNotNone(entry, "approved command did not run")
        self.assertEqual(entry["status"], "ok")
        self.assertIn("echo hello-self-test", entry["name"])
        self.assertTrue(self.logs, "result was not logged after approval")


class TerminalExecutionTests(_TerminalCase):
    def test_run_formats_exit_code_output_and_errors(self) -> None:
        # `echo` is a shell builtin, not an executable: a bare ["echo", ...]
        # argv only works where an echo.exe happens to be on PATH. Use the
        # running interpreter so the test behaves the same on every platform.
        res = term._run([sys.executable, "-c", "print('plain-ok')"], "", 15,
                        "python -c print")
        self.assertTrue(res["ok"])
        self.assertEqual(res["code"], 0)
        self.assertIn("plain-ok", res["out"])

    def test_timeout_is_reported_and_audited(self) -> None:
        with mock.patch.object(term.subprocess, "run",
                               side_effect=subprocess.TimeoutExpired(["sleep"], 1)):
            out = term._execute("sleep 100", ["sleep", "100"], "sh", "", 1)
        self.assertIn("Timed out after 1s", out)
        self.assertNotIn("Exit code", out)
        rows = [e for e in audit.recent(5) if e.get("kind") == "terminal"]
        self.assertEqual(rows[0]["status"], "error")
        self.assertIn("timed out", rows[0]["detail"])

    def test_missing_shell_and_errors_never_raise(self) -> None:
        with mock.patch.object(term.subprocess, "run",
                               side_effect=FileNotFoundError()):
            out = term._execute("x", ["no-such-shell", "-c", "x"], "sh", "", 5)
        self.assertIn("exit code", out.lower())
        self.assertIn("Shell not found", out)
        with mock.patch.object(term.subprocess, "run",
                               side_effect=OSError("boom")):
            res = term._run(["x"], "", 5, "x")
        self.assertFalse(res["ok"])
        self.assertIn("boom", res["err"])

    def test_output_is_bounded(self) -> None:
        big = "a" * (term.MAX_OUTPUT_CHARS + 500)
        out = term._format_result(0, big, "", False, 10)
        self.assertLessEqual(len(out), term.MAX_OUTPUT_CHARS + 60)
        self.assertIn("output truncated", out)
        none = term._format_result(0, "", "", False, 10)
        self.assertIn("(no output)", none)

    def test_build_argv_per_shell(self) -> None:
        with mock.patch.object(term, "_IS_WINDOWS", True):
            argv, label = term._build_argv("dir", "auto")
            self.assertEqual(label, "PowerShell")
            self.assertEqual(argv[0], "powershell")
            self.assertEqual(argv[-1], "dir")
            argv, label = term._build_argv("dir", "cmd")
            self.assertEqual(argv, ["cmd", "/c", "dir"])
            argv, label = term._build_argv("echo hi", "sh")
            self.assertEqual(argv, ["sh", "-lc", "echo hi"])
        with mock.patch.object(term, "_IS_WINDOWS", False):
            argv, label = term._build_argv("ls", "auto")
            self.assertEqual(argv, ["/bin/sh", "-lc", "ls"])
            self.assertEqual(term._build_argv("dir", "cmd"), ([], ""))
            argv, label = term._build_argv("ls", "powershell")
            self.assertEqual(argv[0], "pwsh")

    def test_tool_declaration_shape(self) -> None:
        tool = term.TOOL
        self.assertEqual(tool["name"], "run_command")
        self.assertIn("approve", tool["description"].lower())
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertIn("command", tool["parameters"]["required"])
        self.assertTrue(callable(tool["handler"]))


if __name__ == "__main__":
    unittest.main()
