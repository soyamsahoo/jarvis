"""core/dispatch.py — phone-to-workstation coding dispatch with approval.

No network and no real coding job: folders, config and audit live in temp
directories, `dev_agent._start_improve` is faked, and confirm uses its real
gate with a captured show/hide/listener stub. Covers root config, folder
resolution/confinement, command parsing, approval gating (approve/deny/stale
id/pending slot), busy refusal, result delivery to chat, audit entries, the
dev_agent completion callback, and the Telegram `/code` hook.
"""
from __future__ import annotations

import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from actions import dev_agent
from core import audit, confirm, dispatch
from core import telegram as tg
from memory import config_manager


class _DispatchCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-dispatch-test-")
        self.root = Path(self._tmp.name)
        self._old = {
            "cfg_dir": config_manager.CONFIG_DIR,
            "cfg_file": config_manager.CONFIG_FILE,
            "audit": audit._AUDIT_DIR,
            "confirm": (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
                        confirm._listener, confirm.TIMEOUT_SECONDS,
                        dispatch._player),
        }
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        audit._AUDIT_DIR = self.root / "audit"
        audit.clear()
        with confirm._lock:
            confirm._pending = None
            confirm._cancel_timer_locked()
        self.shown: list[tuple[str, str]] = []
        self.events: list[dict] = []
        self.logs: list[str] = []
        confirm.bind(lambda t, d: self.shown.append((t, d)),
                     lambda: None, self.logs.append)
        confirm.set_listener(self.events.append)
        dispatch.set_player(None)

        # Project roots with markers.
        self.root1 = self.root / "projects"
        self.root2 = self.root / "work"
        self.proj_a = self.root1 / "proj-a"
        self.proj_space = self.root1 / "My Project"
        self.proj_b = self.root2 / "proj-b"
        self.app_root = self.root / "app"
        for folder in (self.proj_a, self.proj_space, self.proj_b, self.app_root):
            folder.mkdir(parents=True)
            (folder / "AGENTS.md").write_text("# rules", encoding="utf-8")
        (self.root1 / "README.md").write_text("not a project", encoding="utf-8")
        (self.root1 / "node_modules").mkdir()
        (self.root1 / ".hidden").mkdir()
        self.outside = self.root / "outside"
        self.outside.mkdir()
        (self.outside / "AGENTS.md").write_text("# rules", encoding="utf-8")
        config_manager.save_code_dispatch_roots(
            [str(self.root1), str(self.root2), str(self.app_root)])
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        with confirm._lock:
            confirm._pending = None
            confirm._cancel_timer_locked()
        (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
         confirm._listener, confirm.TIMEOUT_SECONDS, dispatch._player) = \
            self._old["confirm"]
        config_manager.CONFIG_DIR = self._old["cfg_dir"]
        config_manager.CONFIG_FILE = self._old["cfg_file"]
        audit._AUDIT_DIR = self._old["audit"]
        audit.clear()
        self._tmp.cleanup()


# ── Config ──────────────────────────────────────────────────────────────────
class DispatchConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-dispatch-cfg-")
        self.root = Path(self._tmp.name)
        self._old = (config_manager.CONFIG_DIR, config_manager.CONFIG_FILE)
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        config_manager.CONFIG_DIR, config_manager.CONFIG_FILE = self._old
        self._tmp.cleanup()

    def test_defaults_when_unset(self) -> None:
        cfg = config_manager.get_code_dispatch_config()
        self.assertFalse(cfg["configured"])
        self.assertTrue(cfg["roots"])
        self.assertTrue(any("JarvisProjects" in r for r in cfg["roots"]))

    def test_save_normalises_dedupes_and_clears(self) -> None:
        config_manager._write_config({"gemini_api_key": "keep"})
        saved = config_manager.save_code_dispatch_roots(
            ["  D:\\Work\\Proj  ", "D:\\Work\\Proj", "", None, 42, "D:\\Other"])
        self.assertEqual(saved["roots"], ["D:\\Work\\Proj", "D:\\Other"])
        self.assertTrue(saved["configured"])
        self.assertIn("keep", config_manager.CONFIG_FILE.read_text(encoding="utf-8"))
        cleared = config_manager.save_code_dispatch_roots([])
        self.assertFalse(cleared["configured"])
        # Falling back to defaults means the setting key is gone and read as default.
        self.assertTrue(cleared["roots"])
        data = config_manager.load_api_keys()
        self.assertNotIn("code_dispatch_roots", data)


# ── Folders ─────────────────────────────────────────────────────────────────
class FolderTests(_DispatchCase):
    def test_list_folders_includes_projects_and_skips_noise(self) -> None:
        rows = dispatch.list_folders()
        names = {r["name"] for r in rows}
        self.assertIn("proj-a", names)
        self.assertIn("My Project", names)
        self.assertIn("proj-b", names)
        self.assertIn("app", names)       # a root that is itself a project
        self.assertNotIn("node_modules", names)
        self.assertNotIn(".hidden", names)

    def test_resolve_by_name_case_insensitive_and_full_path(self) -> None:
        folder, why = dispatch.resolve_folder("PROJ-A")
        self.assertEqual(why, "")
        self.assertEqual(folder, self.proj_a.resolve())
        folder, why = dispatch.resolve_folder("my project")
        self.assertEqual(why, "")
        self.assertEqual(folder, self.proj_space.resolve())
        folder, why = dispatch.resolve_folder(str(self.proj_b))
        self.assertEqual(why, "")
        self.assertEqual(folder, self.proj_b.resolve())

    def test_outside_traversal_and_missing_are_refused(self) -> None:
        folder, why = dispatch.resolve_folder(str(self.outside))
        self.assertIsNone(folder)
        self.assertIn("outside", why)
        folder, why = dispatch.resolve_folder("../outside")
        self.assertIsNone(folder)
        self.assertIn("..", why)
        folder, why = dispatch.resolve_folder("does-not-exist")
        self.assertIsNone(folder)
        self.assertIn("No project folder", why)
        folder, why = dispatch.resolve_folder("")
        self.assertIsNone(folder)

    def test_dev_agent_refusal_is_surfaced(self) -> None:
        with mock.patch("actions.dev_agent._refusal",
                        return_value="That is a system folder, sir."):
            folder, why = dispatch.resolve_folder("proj-a")
        self.assertIsNone(folder)
        self.assertIn("system folder", why)


# ── Command parsing ─────────────────────────────────────────────────────────
class CommandTests(_DispatchCase):
    def test_non_code_command_returns_none(self) -> None:
        self.assertIsNone(dispatch.command("/skills"))
        self.assertIsNone(dispatch.command("hello"))

    def test_help_folders_and_status(self) -> None:
        out = dispatch.command("/code")["text"]
        self.assertIn("/code <folder>", out)
        out = dispatch.command("/code help")["text"]
        self.assertIn("approval", out.lower())
        out = dispatch.command("/code folders")["text"]
        self.assertIn("proj-a", out)
        out = dispatch.command("/code status")["text"]
        self.assertIn("No coding job", out)

    def test_status_reports_job_snapshot(self) -> None:
        snap = {"folder": "proj-a", "status": "done", "started": time.time() - 5,
                "finished": time.time(), "summary": "Added a login check.",
                "result": "Done with 'proj-a' in 5s."}
        with mock.patch.object(dev_agent, "job_snapshot", return_value=snap), \
             mock.patch.object(dev_agent, "is_busy", return_value=False):
            out = dispatch.command("/code status")["text"]
        self.assertIn("proj-a", out)
        self.assertIn("done", out)
        self.assertIn("Added a login check", out)

    def test_status_shows_files_progress_and_recent_steps(self) -> None:
        snap = {
            "folder": "proj-a", "status": "testing", "model": "coder-x",
            "request": "fix the login bug", "started": time.time() - 12,
            "finished": None, "summary": "Update auth and tests.",
            "files": {
                "main.py": {"action": "edit", "state": "done"},
                "tests/test_auth.py": {"action": "create", "state": "writing"},
                "old.py": {"action": "edit", "state": "broken"},
            },
            "steps": [[0.1, "Read 3 files"], [3.0, "Writing main.py…"],
                      [7.5, "Testing the changed files…"]],
            "result": "",
        }
        with mock.patch.object(dev_agent, "job_snapshot", return_value=snap), \
             mock.patch.object(dev_agent, "is_busy", return_value=True), \
             mock.patch.object(dev_agent, "is_cancelling", return_value=True):
            out = dispatch.command("/code status")["text"]
        self.assertIn("cancelling", out)
        self.assertIn("Model: coder-x", out)
        self.assertIn("Request: fix the login bug", out)
        self.assertIn("Progress: 1/3 file(s) done, 1 need a look", out)
        self.assertIn("main.py: done (edit)", out)
        self.assertIn("tests/test_auth.py: writing (create)", out)
        self.assertIn("old.py: broken (edit)", out)
        self.assertIn("Recent steps:", out)
        self.assertIn("[7.5s] Testing the changed files", out)

    def test_cancel_reports_no_job_when_idle(self) -> None:
        with mock.patch.object(dev_agent, "is_busy", return_value=False), \
             mock.patch.object(dev_agent, "cancel_job", return_value=False):
            out = dispatch.command("/code cancel")["text"]
        self.assertIn("No coding job is running", out)

    def test_cancel_signals_running_job(self) -> None:
        with mock.patch.object(dev_agent, "is_busy", return_value=True), \
             mock.patch.object(dev_agent, "busy_name", return_value="proj-a"), \
             mock.patch.object(dev_agent, "cancel_job", return_value=True) as cancel:
            out = dispatch.command("/code stop")["text"]
        cancel.assert_called_once()
        self.assertIn("Cancelling the coding job on 'proj-a'", out)
        self.assertIn("/code status", out)
        entries = [e for e in audit.recent(20) if e.get("kind") == "dispatch"]
        self.assertTrue(any("cancel requested" in e.get("detail", "") for e in entries))

    def test_missing_instruction_and_unknown_folder(self) -> None:
        out = dispatch.command("/code proj-a")["text"]
        self.assertIn("Say what to change", out)
        out = dispatch.command("/code nope fix it")["text"]
        self.assertIn("No project folder named 'nope'", out)
        self.assertEqual(confirm.pending(), [])

    def test_quoted_folder_with_space(self) -> None:
        out = dispatch.command('/code "My Project" fix the header')["text"]
        self.assertIn("Approval requested", out)
        pending = confirm.pending()
        self.assertEqual(len(pending), 1)
        self.assertIn("My Project", pending[0]["title"])
        self.assertIn("fix the header", pending[0]["detail"])

    def test_pending_approval_blocks_a_new_request(self) -> None:
        first = dispatch.command("/code proj-a fix one")["text"]
        self.assertIn("Approval requested", first)
        second = dispatch.command("/code proj-b fix two")["text"]
        self.assertIn("Another approval is already waiting", second)
        self.assertEqual(len(confirm.pending()), 1)
        self.assertIn("fix one", confirm.pending()[0]["detail"])

    def test_busy_agent_blocks_request(self) -> None:
        with mock.patch.object(dev_agent, "is_busy", return_value=True), \
             mock.patch.object(dev_agent, "busy_name", return_value="proj-a"):
            out = dispatch.command("/code proj-b fix it")["text"]
        self.assertIn("still working on 'proj-a'", out)
        self.assertEqual(confirm.pending(), [])

    def test_no_interface_bound_refuses_cleanly(self) -> None:
        confirm._show_cb = None
        out = dispatch.command("/code proj-a fix it")["text"]
        self.assertNotIn("Approval requested", out)
        self.assertIn("cannot confirm", out.lower())
        self.assertEqual(confirm.pending(), [])


# ── Approval and result delivery ────────────────────────────────────────────
class ApprovalFlowTests(_DispatchCase):
    def _install_fake_start(self):
        calls: list[dict] = []
        done_event = threading.Event()

        def fake_start(folder_raw, instruction, speak=None, player=None,
                       on_done=None):
            calls.append({"folder": folder_raw, "instruction": instruction,
                          "player": player, "on_done": on_done})
            if on_done:
                on_done("Done with 'proj-a' in 3s: changed main.py.")
            done_event.set()
            return "[STARTED] working in background"

        return calls, done_event, fake_start

    def test_approve_starts_job_and_sends_result_to_chat(self) -> None:
        calls, done, fake_start = self._install_fake_start()
        notes: list[str] = []
        with mock.patch.object(dev_agent, "_start_improve", side_effect=fake_start):
            out = dispatch.command("/code proj-a fix the login bug",
                                   notify=notes.append)["text"]
            self.assertIn("Approval requested", out)
            self.assertEqual(calls, [])          # nothing runs before approval
            self.assertEqual(notes, [])
            pending = confirm.pending()
            self.assertEqual(len(pending), 1)
            self.assertIn("Code task: proj-a", pending[0]["title"])
            self.assertIn(str(self.proj_a.resolve()), pending[0]["detail"])

            status = confirm.resolve(True, pending[0]["id"], source="telegram")
            self.assertEqual(status, "approved")
            self.assertTrue(done.wait(3.0), "approved job never ran")
            for _ in range(30):
                if any("Coding task finished" in n for n in notes):
                    break
                time.sleep(0.02)
        self.assertEqual(len(calls), 1)
        self.assertEqual(Path(calls[0]["folder"]), self.proj_a.resolve())
        self.assertEqual(calls[0]["instruction"], "fix the login bug")
        self.assertTrue(any("started on 'proj-a'" in n for n in notes))
        result = next(n for n in notes if "Coding task finished" in n)
        self.assertIn("changed main.py", result)
        dispatch_entries = [e for e in audit.recent(50) if e.get("kind") == "dispatch"]
        statuses = {e.get("status") for e in dispatch_entries}
        self.assertIn("pending", statuses)
        self.assertIn("ok", statuses)

    def test_deny_runs_nothing_and_audits(self) -> None:
        calls, done, fake_start = self._install_fake_start()
        with mock.patch.object(dev_agent, "_start_improve", side_effect=fake_start):
            dispatch.command("/code proj-a fix it", notify=lambda m: None)
            pending = confirm.pending()[0]
            status = confirm.resolve(False, pending["id"], source="phone")
            self.assertEqual(status, "denied")
            time.sleep(0.1)
        self.assertEqual(calls, [])
        self.assertFalse(done.is_set())
        self.assertTrue(any("denied" in e.get("status", "")
                            for e in audit.recent(20) if e.get("kind") == "approval"))

    def test_wrong_approval_id_does_not_start(self) -> None:
        calls, done, fake_start = self._install_fake_start()
        with mock.patch.object(dev_agent, "_start_improve", side_effect=fake_start):
            dispatch.command("/code proj-a fix it", notify=lambda m: None)
            self.assertEqual(confirm.resolve(True, "wrong-id"), "missing")
            time.sleep(0.05)
        self.assertEqual(calls, [])
        self.assertEqual(len(confirm.pending()), 1)

    def test_start_refusal_is_sent_to_chat(self) -> None:
        notes: list[str] = []
        with mock.patch.object(dev_agent, "_start_improve",
                               return_value="I am still working on 'other', sir."):
            dispatch.command("/code proj-a fix it", notify=notes.append)
            confirm.resolve(True, confirm.pending()[0]["id"])
            for _ in range(50):
                if notes:
                    break
                time.sleep(0.02)
        self.assertTrue(any("still working on 'other'" in n for n in notes))

    def test_cancelled_result_uses_cancelled_wording(self) -> None:
        notes: list[str] = []
        done = threading.Event()

        def fake_start(folder_raw, instruction, speak=None, player=None, on_done=None):
            if on_done:
                on_done("Cancelled the coding job on 'proj-a'. "
                        "Put 'proj-a' back as it was before the change.")
            done.set()
            return "[STARTED] working"

        with mock.patch.object(dev_agent, "_start_improve", side_effect=fake_start):
            dispatch.command("/code proj-a fix it", notify=notes.append)
            confirm.resolve(True, confirm.pending()[0]["id"])
            self.assertTrue(done.wait(3.0))
            for _ in range(30):
                if any("cancelled on" in n for n in notes):
                    break
                time.sleep(0.02)
        self.assertTrue(any("Coding task cancelled on 'proj-a'" in n for n in notes))

    def test_hud_player_receives_result(self) -> None:
        class FakePlayer:
            def __init__(self):
                self.logged: list[str] = []
                self.content: list[tuple[str, str]] = []
            def write_log(self, text):
                self.logged.append(text)
            def show_content(self, title, text):
                self.content.append((title, text))

        player = FakePlayer()
        notes: list[str] = []
        calls, done, fake_start = self._install_fake_start()
        with mock.patch.object(dev_agent, "_start_improve", side_effect=fake_start):
            dispatch.command("/code proj-a fix it", notify=notes.append, player=player)
            confirm.resolve(True, confirm.pending()[0]["id"])
            self.assertTrue(done.wait(3.0))
            for _ in range(30):
                if any("Code Dispatch" in c[0] for c in player.content):
                    break
                time.sleep(0.02)
        self.assertTrue(any("Code Dispatch" in c[0] for c in player.content))
        self.assertTrue(any("Coding task finished" in n for n in notes))


# ── dev_agent completion callback ───────────────────────────────────────────
class DevAgentCallbackTests(unittest.TestCase):
    def test_run_job_calls_on_done_with_result(self) -> None:
        got: list[str] = []
        done = threading.Event()

        def fake_job():
            return "Done with 'x' in 1s."

        def on_done(result):
            got.append(result)
            done.set()

        old_job = dev_agent._JOB
        dev_agent._JOB = {"folder": "x", "status": "starting", "files": {},
                          "steps": [], "started": time.time(), "finished": None,
                          "result": "", "summary": "", "request": "", "model": ""}
        acquired = dev_agent._job_lock.acquire(blocking=False)
        self.assertTrue(acquired)
        try:
            with mock.patch.object(dev_agent, "_publish"):
                out = dev_agent._run_job(fake_job, "x", "model", on_done=on_done)
            self.assertTrue(out.startswith("[STARTED]"))
            self.assertTrue(done.wait(3.0))
            self.assertEqual(got, ["Done with 'x' in 1s."])
        finally:
            done = None
            if dev_agent._job_lock.locked():
                try:
                    dev_agent._job_lock.release()
                except RuntimeError:
                    pass
            dev_agent._JOB = old_job


# ── Dev-agent cancellation ──────────────────────────────────────────────────
class DevAgentCancelTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_job = dev_agent._JOB
        dev_agent._cancel_event.clear()
        dev_agent._set_restore(None)
        # Make sure no stale lock from another test blocks a new job.
        while dev_agent._job_lock.locked():
            try:
                dev_agent._job_lock.release()
            except RuntimeError:
                break
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        dev_agent._cancel_event.clear()
        dev_agent._set_restore(None)
        dev_agent._JOB = self._old_job
        while dev_agent._job_lock.locked():
            try:
                dev_agent._job_lock.release()
            except RuntimeError:
                break

    def _active_job(self, folder: str = "proj-a") -> dict:
        return {"folder": folder, "status": "working", "files": {},
                "steps": [], "started": time.time(), "finished": None,
                "result": "", "summary": "", "request": "fix", "model": "m"}

    def test_checkpoint_raises_when_cancelled(self) -> None:
        dev_agent._checkpoint()          # clear event passes
        dev_agent._cancel_event.set()
        with self.assertRaises(dev_agent.JobCancelled):
            dev_agent._checkpoint()

    def test_cancel_job_false_when_idle(self) -> None:
        dev_agent._JOB = {}
        self.assertFalse(dev_agent.cancel_job())
        self.assertFalse(dev_agent._cancel_event.is_set())

    def test_cancel_job_marks_active_job_cancelling(self) -> None:
        dev_agent._JOB = self._active_job()
        self.assertTrue(dev_agent._job_lock.acquire(blocking=False))
        with mock.patch.object(dev_agent, "_publish"):
            self.assertTrue(dev_agent.cancel_job())
        self.assertTrue(dev_agent._cancel_event.is_set())
        self.assertEqual(dev_agent._JOB["status"], "cancelling")
        self.assertTrue(dev_agent.is_cancelling())

    def test_run_job_stops_cancelled_job_and_calls_on_done(self) -> None:
        dev_agent._JOB = self._active_job("x")
        acquired = dev_agent._job_lock.acquire(blocking=False)
        self.assertTrue(acquired)
        got: list[str] = []
        done = threading.Event()
        started = threading.Event()

        def job():
            started.set()
            for _ in range(500):
                dev_agent._checkpoint()
                time.sleep(0.01)
            return "finished anyway"

        def on_done(result):
            got.append(result)
            done.set()

        with mock.patch.object(dev_agent, "_publish"):
            out = dev_agent._run_job(job, "x", "model", on_done=on_done)
            self.assertTrue(out.startswith("[STARTED]"))
            self.assertTrue(started.wait(2.0))
            self.assertTrue(dev_agent.cancel_job())
            self.assertTrue(done.wait(3.0), "cancelled job did not finish")
        self.assertTrue(got)
        self.assertTrue(got[0].startswith("Cancelled the coding job on 'x'"))
        self.assertEqual(dev_agent._JOB["status"], "cancelled")
        self.assertEqual(dev_agent._JOB["result"], got[0])

    def test_run_job_uses_restore_callback_on_cancel(self) -> None:
        dev_agent._JOB = self._active_job("x")
        self.assertTrue(dev_agent._job_lock.acquire(blocking=False))
        restored: list[bool] = []
        done = threading.Event()

        def restore():
            restored.append(True)
            return "Put 'x' back as it was before the change."

        def job():
            dev_agent._checkpoint()
            return "never"

        dev_agent._set_restore(restore)
        dev_agent._cancel_event.set()
        with mock.patch.object(dev_agent, "_publish"):
            dev_agent._run_job(job, "x", "model", on_done=lambda r: done.set())
            self.assertTrue(done.wait(2.0))
        self.assertEqual(restored, [True])
        self.assertIn("Put 'x' back", dev_agent._JOB["result"])
        self.assertIsNone(dev_agent._restore_cb)

    def test_improve_folder_checks_cancel_before_scanning(self) -> None:
        dev_agent._JOB = {}
        with tempfile.TemporaryDirectory(prefix="jarvis-cancel-folder-") as td:
            folder = Path(td)
            (folder / "main.py").write_text("print(1)\n", encoding="utf-8")
            dev_agent._cancel_event.set()
            with self.assertRaises(dev_agent.JobCancelled):
                dev_agent._improve_folder(folder, "do something")


# ── Telegram /code hook ─────────────────────────────────────────────────────
class _FakeBridge(tg.TelegramBridge):
    def __init__(self) -> None:
        super().__init__()
        self._token = "test-token"
        self._http = object()
        self.sent: list[tuple[int, str]] = []

    def _send_raw(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return len(self.sent) + 100

    def send_message(self, text, chat_id=None) -> bool:
        self.sent.append((int(chat_id), str(text)))
        return True


class TelegramDispatchTests(_DispatchCase):
    def setUp(self) -> None:
        super().setUp()
        self.bridge = _FakeBridge()
        self.bridge._allowed = [111]

    def test_help_mentions_code(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/help"})
        self.assertIn("/code", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_code_command_requests_approval_and_not_queues_model_turn(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/code proj-a fix the login bug"})
        self.assertIsNone(self.bridge.next_command())
        self.assertEqual(self.bridge.sent[-1][0], 111)
        self.assertIn("Approval requested", self.bridge.sent[-1][1])
        self.assertEqual(len(confirm.pending()), 1)

    def test_approved_result_returns_to_the_same_chat(self) -> None:
        calls, done, fake_start = self._install_fake()
        with mock.patch.object(dev_agent, "_start_improve", side_effect=fake_start):
            self.bridge._handle_message({"chat": {"id": 111},
                                         "text": "/code proj-a add tests"})
            pending = confirm.pending()[0]
            self.assertEqual(confirm.resolve(True, pending["id"], source="telegram"),
                             "approved")
            self.assertTrue(done.wait(3.0))
            for _ in range(40):
                if any("Coding task finished" in t for _, t in self.bridge.sent):
                    break
                time.sleep(0.02)
        texts = [t for cid, t in self.bridge.sent if cid == 111]
        self.assertTrue(any("started on 'proj-a'" in t for t in texts))
        self.assertTrue(any("Coding task finished on 'proj-a'" in t for t in texts))
        self.assertTrue(any("changed main.py" in t for t in texts))

    def test_unpaired_chat_cannot_use_code(self) -> None:
        self.bridge._handle_message({"chat": {"id": 999},
                                     "text": "/code proj-a fix it"})
        self.assertIn("not paired", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())
        self.assertEqual(confirm.pending(), [])

    def test_dispatch_failure_is_reported(self) -> None:
        with mock.patch("core.dispatch.command", side_effect=RuntimeError("boom")):
            self.bridge._handle_message({"chat": {"id": 111}, "text": "/code"})
        self.assertIn("unavailable", self.bridge.sent[-1][1].lower())

    def _install_fake(self):
        calls = []
        done = threading.Event()

        def fake_start(folder_raw, instruction, speak=None, player=None,
                       on_done=None):
            calls.append((folder_raw, instruction))
            if on_done:
                on_done("Done with 'proj-a': changed main.py.")
            done.set()
            return "[STARTED] working"

        return calls, done, fake_start


if __name__ == "__main__":
    unittest.main()
