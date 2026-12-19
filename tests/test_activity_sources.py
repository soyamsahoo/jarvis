"""The activity trail beyond tools: routines and background tasks.

The ACTIVITY panel is only trustworthy if it shows the things the assistant
did *without* being asked, not just the calls the user watched happen.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from core import audit
from core.routines.engine import RoutineEngine


class _Host:
    def __init__(self, fail: bool = False) -> None:
        self.said: list[str] = []
        self.fail = fail

    def ready(self) -> bool:
        return True

    def idle_seconds(self) -> float:
        return 0.0

    def say(self, text: str) -> None:
        self.said.append(text)

    def prompt(self, text: str) -> None:
        self.said.append(text)

    def start_task(self, *args) -> None:
        pass

    def builtin(self, name: str, options: dict) -> None:
        if self.fail:
            raise RuntimeError("not connected")

    def log(self, text: str) -> None:
        pass


class ActivitySourceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-activity-")
        root = Path(self._tmp.name)
        self._old_audit_dir = audit._AUDIT_DIR
        audit._AUDIT_DIR = root / "audit"
        audit.clear()
        self._root = root
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        audit.clear()
        audit._AUDIT_DIR = self._old_audit_dir
        self._tmp.cleanup()

    def _engine(self, host: _Host) -> RoutineEngine:
        return RoutineEngine(self._root / "routines.json", host,
                             autostart=False, log=lambda _m: None)

    def test_a_spoken_routine_records_what_it_said(self) -> None:
        host = _Host()
        eng = self._engine(host)
        routine = eng.add("Morning stretch", "say", text="Stand up and stretch.",
                          trigger={"type": "startup"})
        result = eng._fire(eng._find(routine["id"]))

        self.assertEqual(result, "ran")
        self.assertEqual(host.said, ["Stand up and stretch."])
        entry = audit.recent(1)[0]
        self.assertEqual(entry["kind"], "routine")
        self.assertEqual(entry["name"], "Morning stretch")
        self.assertEqual(entry["detail"], "Stand up and stretch.")
        self.assertEqual(entry["status"], "ok")

    def test_a_failed_routine_is_recorded_as_an_error(self) -> None:
        eng = self._engine(_Host(fail=True))
        routine = eng.add("Briefing", "builtin", trigger={"type": "startup"},
                          builtin="briefing")
        result = eng._fire(eng._find(routine["id"]))

        self.assertIn("failed", result)
        entry = audit.recent(1)[0]
        self.assertEqual(entry["status"], "error")
        self.assertIn("not connected", entry["detail"])

    def test_a_finished_task_records_its_result(self) -> None:
        from core.tasks import desktop

        class Player:
            def write_log(self, _text: str) -> None:
                pass

        old = desktop._player
        desktop._player = Player()
        self.addCleanup(lambda: setattr(desktop, "_player", old))

        desktop._notify("done", {
            "title": "Compare SSDs",
            "deliver": "silent",
            "result": "The Samsung 990 Pro is the better value.",
        }, "")

        entry = audit.recent(1)[0]
        self.assertEqual(entry["kind"], "task")
        self.assertEqual(entry["name"], "Compare SSDs")
        self.assertIn("990 Pro", entry["detail"])
        self.assertEqual(entry["status"], "ok")

    def test_a_failed_task_is_an_error_with_the_reason(self) -> None:
        from core.tasks import desktop

        class Player:
            def write_log(self, _text: str) -> None:
                pass

        old = desktop._player
        desktop._player = Player()
        self.addCleanup(lambda: setattr(desktop, "_player", old))

        desktop._notify("failed", {
            "title": "Nightly report",
            "deliver": "silent",
            "error": "model quota exhausted",
        }, "")

        entry = audit.recent(1)[0]
        self.assertEqual(entry["status"], "error")
        self.assertIn("quota", entry["detail"])

    def test_progress_rounds_do_not_flood_the_panel(self) -> None:
        from core.tasks import desktop

        desktop._notify("progress", {"title": "Research", "deliver": "silent"},
                        "round 2")
        self.assertEqual(audit.recent(5), [])


class TaskAlertTests(unittest.TestCase):
    """A finished task has to find the user, not wait in a panel.

    The card is the visible half of the notification; `deliver == "silent"` is
    the user saying they do not want to be interrupted, so it must stay quiet
    on every surface, including this one.
    """

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-task-alert-")
        self._old_audit_dir = audit._AUDIT_DIR
        audit._AUDIT_DIR = Path(self._tmp.name) / "audit"
        audit.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        audit.clear()
        audit._AUDIT_DIR = self._old_audit_dir
        self._tmp.cleanup()

    def _notify(self, event: str, task: dict) -> list[tuple]:
        from core.tasks import desktop

        class Player:
            def __init__(self) -> None:
                self.alerts: list[tuple] = []
                self.logged: list[str] = []

            def write_log(self, text: str) -> None:
                self.logged.append(text)

            def show_content(self, _title: str, _body: str) -> None:
                pass

            def show_alert(self, title: str, message: str, detail: str = "",
                           kind: str = "info") -> None:
                self.alerts.append((title, message, detail, kind))

        player = Player()
        old = desktop._player
        desktop._player = player
        self.addCleanup(lambda: setattr(desktop, "_player", old))
        desktop._notify(event, task, "")
        return player.alerts

    def test_a_finished_task_raises_a_done_card(self) -> None:
        alerts = self._notify("done", {
            "title": "Compare SSDs", "deliver": "voice",
            "result": "The Samsung 990 Pro is the better value.",
        })
        self.assertEqual(len(alerts), 1)
        title, message, detail, kind = alerts[0]
        self.assertEqual(title, "BACKGROUND TASK FINISHED")
        self.assertEqual(message, "Compare SSDs")
        self.assertIn("990 Pro", detail)
        self.assertEqual(kind, "done")

    def test_a_failed_task_raises_a_failed_card(self) -> None:
        alerts = self._notify("failed", {
            "title": "Nightly report", "deliver": "voice",
            "error": "model quota exhausted",
        })
        self.assertEqual(len(alerts), 1)
        self.assertEqual(alerts[0][3], "failed")
        self.assertIn("quota", alerts[0][2])

    def test_silent_delivery_raises_no_card(self) -> None:
        self.assertEqual(self._notify("done", {
            "title": "Compare SSDs", "deliver": "silent", "result": "done",
        }), [])
        self.assertEqual(self._notify("failed", {
            "title": "Nightly report", "deliver": "silent", "error": "quota",
        }), [])


if __name__ == "__main__":
    unittest.main()
