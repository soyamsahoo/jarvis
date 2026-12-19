"""core/watches.py and actions/watch.py - the "tell me when..." path."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from core import watches
from core.watches import WatchEngine


def _process_target() -> str:
    return "ping" if os.name == "nt" else "sleep"


def _process_command() -> list[str]:
    return ["ping", "-n", "30", "127.0.0.1"] if os.name == "nt" else ["sleep", "30"]


class WatchEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-watch-")
        self.root = Path(self._tmp.name)
        self.store = self.root / "watches.json"
        self.engine = WatchEngine(store=self.store)
        self.fired: list[tuple[dict, str]] = []
        self.engine.set_notify(lambda w, d: self.fired.append((w, d)))

    def tearDown(self) -> None:
        self._tmp.cleanup()

    # -- file ---------------------------------------------------------------
    def test_file_appear_fires_once_and_persists(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()
        watch = self.engine.add(
            "file", str(inbox), pattern="*.txt", message="A note arrived")
        self.assertEqual(watch["target_kind"], "dir")
        self.assertTrue(watch["summary"].startswith("new file"))
        self.assertEqual(len(self.engine.list()), 1)

        (inbox / "note.txt").write_text("hello", encoding="utf-8")
        self.engine._poll_once()

        self.assertEqual(len(self.fired), 1)
        self.assertIn("note.txt", self.fired[0][1])
        self.assertFalse(self.engine.list()[0]["enabled"])

        restored = WatchEngine(store=self.store)
        items = restored.list()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], watch["id"])
        self.assertFalse(items[0]["enabled"])
        self.assertEqual(items[0]["fired_count"], 1)

    def test_file_change_fires_on_size_or_mtime(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()
        target = inbox / "draft.txt"
        target.write_text("one", encoding="utf-8")
        self.engine.add(
            "file", str(inbox), pattern="*.txt", mode="change",
            message="The draft changed")
        self.engine._poll_once()          # establishes the same baseline again
        self.assertEqual(self.fired, [])

        target.write_text("one plus more", encoding="utf-8")
        self.engine._poll_once()
        self.assertEqual(len(self.fired), 1)
        self.assertIn("draft.txt", self.fired[0][1])

    def test_restart_marks_a_change_that_happened_while_off(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()
        watch = self.engine.add(
            "file", str(inbox), pattern="*.log", once=False,
            message="A log appeared")
        # Pretend the watch was created ten minutes ago so the restart notice
        # is due; the threshold is five minutes.
        data = json.loads(self.store.read_text(encoding="utf-8"))
        data["watches"][0]["baseline_at"] = time.time() - 600
        self.store.write_text(json.dumps(data), encoding="utf-8")

        restored = WatchEngine(store=self.store)
        restored.set_notify(lambda w, d: self.fired.append((w, d)))
        (inbox / "late.log").write_text("x", encoding="utf-8")
        restored._poll_once()

        self.assertEqual(len(self.fired), 1)
        self.assertIn("while I was not running", self.fired[0][1])

    def test_recurring_cooldown_holds_the_trigger_instead_of_losing_it(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()
        self.engine.add(
            "file", str(inbox), pattern="*.txt", once=False,
            message="Something arrived")

        (inbox / "a.txt").write_text("a", encoding="utf-8")
        self.engine._poll_once()
        self.assertEqual(len(self.fired), 1)

        (inbox / "b.txt").write_text("b", encoding="utf-8")
        self.engine._poll_once()          # inside the 30s cooldown
        self.assertEqual(len(self.fired), 1)

        # Expire the cooldown. b.txt must still be pending, not swallowed by
        # the baseline update on the suppressed poll.
        self.engine._watches[0]["last_fired"] = 0.0
        self.engine._poll_once()
        self.assertEqual(len(self.fired), 2)
        self.assertIn("b.txt", self.fired[1][1])

    # -- process ------------------------------------------------------------
    def test_process_stop_fires(self) -> None:
        proc = subprocess.Popen(
            _process_command(),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            # Wait until the process is actually visible before taking the
            # baseline: on a loaded machine 0.25 s is not always enough for
            # spawn to appear in psutil's table, and a baseline of "not
            # running" makes the stop undetectable.
            deadline = time.monotonic() + 5.0
            while (time.monotonic() < deadline
                   and _process_target() not in watches._process_names()):
                time.sleep(0.05)
            self.engine.add("process", _process_target(), mode="stop",
                            message="The helper stopped")
            proc.terminate()
            proc.wait(timeout=5)
            self.engine._poll_once()
            self.assertEqual(len(self.fired), 1)
            self.assertIn("stopped", self.fired[0][1])
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=5)

    def test_process_names_are_normalised(self) -> None:
        watch = self.engine.add("process", "C:\\Program Files\\Demo\\DEMO.EXE")
        self.assertEqual(watch["target"], "demo")
        self.assertEqual(watch["summary"], "starts: demo")

    # -- window -------------------------------------------------------------
    def test_window_watch_summary_and_empty_baseline(self) -> None:
        try:
            import pygetwindow  # noqa: F401
        except Exception as exc:
            self.skipTest(f"pygetwindow unavailable: {exc}")
        watch = self.engine.add(
            "window", "a-title-that-does-not-exist-xyz", mode="appear")
        self.assertEqual(watch["summary"],
                         "window appears: a-title-that-does-not-exist-xyz")
        self.assertEqual(self.engine._poll_once(), None)

    # -- editing and validation --------------------------------------------
    def test_remove_matching_and_clear(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()
        self.engine.add("file", str(inbox), message="alpha watch")
        self.engine.add("file", str(inbox), message="beta watch")
        self.assertEqual(self.engine.remove_matching("alpha"), 1)
        self.assertEqual(len(self.engine.list()), 1)
        self.assertEqual(self.engine.clear(), 1)
        self.assertEqual(self.engine.list(), [])

    def test_invalid_input_is_an_error_not_a_crash(self) -> None:
        with self.assertRaises(ValueError):
            self.engine.add("nope", "x")
        with self.assertRaises(ValueError):
            self.engine.add("file", "")
        with self.assertRaises(ValueError):
            self.engine.add("file", str(self.root), mode="disappear")
        with self.assertRaises(ValueError):
            self.engine.add("process", "   ")


class WatchActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-watch-action-")
        self.root = Path(self._tmp.name)
        self._old_engine = watches._ENGINE
        self.engine = WatchEngine(store=self.root / "watches.json")
        watches._ENGINE = self.engine
        from actions import watch as action
        self.action = action

    def tearDown(self) -> None:
        watches._ENGINE = self._old_engine
        self._tmp.cleanup()

    def test_add_list_remove_clear(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()

        result = self.action.watch_for({
            "action": "add", "kind": "file", "target": str(inbox),
            "pattern": "*.pdf", "message": "A PDF arrived",
        })
        self.assertIn("Watching:", result)
        self.assertIn("A PDF arrived", result)

        listing = self.action.watch_for({"action": "list"})
        self.assertIn("Watches:", listing)
        self.assertIn("new file", listing)

        watch_id = self.engine.list()[0]["id"]
        removed = self.action.watch_for({"action": "remove", "id": watch_id})
        self.assertIn("Removed 1", removed)

        self.action.watch_for({
            "action": "add", "kind": "file", "target": str(inbox),
        })
        cleared = self.action.watch_for({"action": "clear"})
        self.assertIn("Cleared 1", cleared)

    def test_bad_requests_return_sentences(self) -> None:
        self.assertIn("need a target", self.action.watch_for({"action": "add"}))
        self.assertIn("Use action", self.action.watch_for({"action": "bogus"}))
        self.assertIn("could not set", self.action.watch_for({
            "action": "add", "kind": "nope", "target": "x",
        }))
        self.assertIn("No watches", self.action.watch_for({"action": "list"}))

    def test_player_is_told_about_a_new_watch(self) -> None:
        inbox = self.root / "inbox"
        inbox.mkdir()
        lines: list[str] = []

        class Player:
            def write_log(self, text: str) -> None:
                lines.append(text)

        self.action.watch_for({
            "action": "add", "kind": "file", "target": str(inbox),
        }, player=Player())
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("WATCH:"))

    def test_tool_declaration_is_well_formed(self) -> None:
        tool = self.action.TOOL
        self.assertEqual(tool["name"], "watch_for")
        self.assertIn("handler", tool)
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertIn("action", tool["parameters"]["required"])
        self.assertEqual(set(tool["parameters"]["properties"]["action"]["enum"]),
                         {"add", "list", "remove", "clear"})


if __name__ == "__main__":
    unittest.main()
