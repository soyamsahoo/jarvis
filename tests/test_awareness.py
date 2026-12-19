"""core/awareness.py and actions/context.py — knowing what is in front.

The sampler is fed fake foreground windows and idle clocks here; no real
desktop is read and no thread is started.
"""
from __future__ import annotations

import time
import unittest

from core import awareness


_EMPTY = {
    "available": False, "foreground": False, "app": "", "title": "", "pid": 0,
    "since": 0.0, "title_since": 0.0, "focus_since": 0.0,
    "idle_seconds": 0.0, "is_idle": False, "sampled": 0.0, "error": "",
}


class AwarenessTests(unittest.TestCase):
    def setUp(self) -> None:
        awareness.stop()
        with awareness._lock:
            self._old_state = dict(awareness._state)
            self._old_transitions = list(awareness._transitions)
            awareness._state.clear()
            awareness._state.update(_EMPTY)
            awareness._transitions.clear()
        self._fg = ("Code.exe", "context.py — Mark-LVII-main", 4242)
        self._idle = 5.0
        self._old_fg = awareness._foreground
        self._old_idle = awareness._idle_seconds
        awareness._foreground = lambda: self._fg
        awareness._idle_seconds = lambda: self._idle
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        with awareness._lock:
            awareness._state.clear()
            awareness._state.update(self._old_state)
            awareness._transitions.clear()
            awareness._transitions.extend(self._old_transitions)
        awareness._foreground = self._old_fg
        awareness._idle_seconds = self._old_idle

    def _age(self, seconds: float) -> None:
        """Pretend the current window started `seconds` ago."""
        with awareness._lock:
            awareness._state["since"] -= seconds
            awareness._state["title_since"] -= seconds
            awareness._state["focus_since"] -= seconds

    def test_first_sample_records_a_start(self) -> None:
        awareness._sample()

        s = awareness.snapshot()
        self.assertTrue(s["available"])
        self.assertTrue(s["foreground"])
        self.assertEqual(s["app"], "Code.exe")
        self.assertEqual(s["pid"], 4242)
        self.assertFalse(s["is_idle"])
        self.assertEqual(awareness.recent(1)[0]["kind"], "start")

    def test_describe_names_the_app_and_title(self) -> None:
        awareness._sample()
        text = awareness.describe()

        self.assertIn("Visual Studio Code", text)
        self.assertIn("context.py", text)
        self.assertIn("under a minute", text)

    def test_an_app_switch_remembers_the_previous_app(self) -> None:
        awareness._sample()
        self._age(120)
        self._fg = ("chrome.exe", "Search — Google Chrome", 77)
        awareness._sample()

        last = awareness.recent(1)[0]
        self.assertEqual(last["kind"], "app")
        self.assertEqual(last["prev_app"], "Code.exe")
        self.assertGreaterEqual(last["seconds"], 119)
        text = awareness.describe(include_recent=True)
        self.assertIn("Before that:", text)
        self.assertIn("Visual Studio Code", text)

    def test_a_title_change_stays_in_the_same_app(self) -> None:
        awareness._sample()
        self._fg = ("Code.exe", "awareness.py — Mark-LVII-main", 4242)
        awareness._sample()

        last = awareness.recent(1)[0]
        self.assertEqual(last["kind"], "title")
        self.assertEqual(last["app"], "Code.exe")
        self.assertIn("awareness.py", last["title"])

    def test_idle_is_recorded_once_per_crossing(self) -> None:
        awareness._sample()
        self._idle = 600.0
        awareness._sample()
        awareness._sample()

        kinds = [r["kind"] for r in awareness.recent(10)]
        self.assertEqual(kinds.count("idle"), 1)
        self.assertIn("idle for 10 minutes", awareness.describe())

    def test_returning_from_idle_resets_the_active_stretch(self) -> None:
        awareness._sample()
        self._idle = 600.0
        awareness._sample()
        self._idle = 2.0
        awareness._sample()

        self.assertEqual(awareness.recent(1)[0]["kind"], "active")
        self.assertFalse(awareness.snapshot()["is_idle"])

    def test_no_foreground_keeps_the_last_window(self) -> None:
        awareness._sample()
        self._fg = ("", "", 0)
        awareness._idle = 4.0
        awareness._sample()

        s = awareness.snapshot()
        self.assertEqual(s["app"], "Code.exe")
        self.assertFalse(s["foreground"])
        self.assertTrue(s["available"])
        self.assertIn("No window has focus", awareness.describe())

    def test_an_unreadable_desktop_is_honest(self) -> None:
        self._fg = ("", "", 0)
        self._idle = None
        awareness._sample()

        self.assertFalse(awareness.snapshot()["available"])
        self.assertIn("cannot read the foreground window",
                      awareness.describe())

    def test_summary_line_is_short_and_empty_before_a_sample(self) -> None:
        self.assertEqual(awareness.summary_line(), "")
        awareness._sample()
        self.assertTrue(awareness.summary_line().startswith("CODE · "))

    def test_idle_summary_line(self) -> None:
        awareness._sample()
        self._idle = 480.0
        awareness._sample()
        self.assertEqual(awareness.summary_line(), "IDLE · 8m")

    def test_the_history_is_bounded(self) -> None:
        for i in range(awareness.MAX_TRANSITIONS + 40):
            self._fg = (f"app{i}.exe", f"window {i}", i + 1)
            awareness._sample()
        self.assertLessEqual(len(awareness.recent(awareness.MAX_TRANSITIONS + 100)),
                             awareness.MAX_TRANSITIONS)

    def test_bad_recent_limit_does_not_raise(self) -> None:
        awareness._sample()
        self.assertIsInstance(awareness.describe(include_recent=True,
                                                 recent_limit="many"), str)

    def test_snapshot_never_raises_when_the_os_does(self) -> None:
        def boom():
            raise RuntimeError("no desktop")
        awareness._foreground = boom
        awareness._idle_seconds = boom
        self.assertIsInstance(awareness.describe(), str)


class CurrentContextActionTests(unittest.TestCase):
    def setUp(self) -> None:
        from actions import context as action
        self.action = action
        self.calls = []
        self._old = action.awareness.describe
        action.awareness.describe = self._fake
        self.addCleanup(lambda: setattr(action.awareness, "describe", self._old))

    def _fake(self, include_recent=False, recent_limit=4):
        self.calls.append((include_recent, recent_limit))
        return "You are in Visual Studio Code."

    def test_arguments_reach_the_sampler(self) -> None:
        text = self.action.current_context(
            {"include_recent": True, "recent_limit": "3"})
        self.assertIn("Visual Studio Code", text)
        self.assertEqual(self.calls, [(True, 3)])

    def test_bad_values_fall_back(self) -> None:
        self.action.current_context({"include_recent": "yes",
                                     "recent_limit": "many"})
        self.assertEqual(self.calls, [(True, 4)])
        self.action.current_context(None)
        self.assertEqual(self.calls[-1], (False, 4))

    def test_a_failure_is_a_sentence(self) -> None:
        self.action.awareness.describe = lambda **_k: (_ for _ in ()).throw(
            RuntimeError("boom"))
        self.assertIn("could not read", self.action.current_context({}))

    def test_tool_declaration(self) -> None:
        tool = self.action.TOOL
        self.assertEqual(tool["name"], "current_context")
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertIn("include_recent", tool["parameters"]["properties"])
        self.assertEqual(tool["tier"], "core")


if __name__ == "__main__":
    unittest.main()
