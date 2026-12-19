"""core/vision.py + actions/screen_watch.py — continuous screen perception.

No real screen is read here. The OS seams in core.vision are patched with fake
foreground / pixel / cursor / privacy functions, and screenview.look is
replaced with a fake View. What is pinned is the behaviour the assistant relies
on: change detection in order, privacy skipping a blacklisted window before any
pixel is grabbed, the rolling history, waiting for a change, and the tool's
actions (now / history / wait / read / search / cursor / start / stop).
"""
from __future__ import annotations

import json
import time
import unittest

from actions import _screen
from actions import screen_watch as mod
from core import vision, screenview
from core.vision import forget

_OPEN = "<<<UNTRUSTED source=screen>>>\n"
_CLOSE = "\n<<<END UNTRUSTED>>>"


def _el(eid, role, name, left=0, top=0, width=100, height=30, *,
        value="", enabled=True):
    return screenview.Element(
        eid=eid, role=role, name=name, value=value,
        left=left, top=top, width=width, height=height,
        enabled=enabled,
    )


def _view(elements=(), *, app="Code.exe", title="main.py — Mark-LVII-main",
          degraded=False, reason="", source="uia", windows=()):
    return screenview.View(
        os_name="windows", source=source if not degraded else "none",
        degraded=degraded, reason=reason, app=app, title=title, pid=42,
        bounds=(0, 0, 1920, 1080), window_rect=(0, 0, 1200, 800),
        elements=list(elements),
        windows=list(windows) or [(app, title), ("chrome.exe", "Docs")],
        digest="d", stable_digest="d", scan_ms=12.0,
    )


def _payload(result: str) -> dict:
    start = result.index(_OPEN) + len(_OPEN)
    end = result.rindex(_CLOSE)
    return json.loads(result[start:end])


class _VisionBase(unittest.TestCase):
    def setUp(self) -> None:
        self._orig = (
            vision._read_foreground, vision._read_pixels, vision._read_cursor,
            vision._read_bounds, vision._is_private,
        )
        self.fg = ("Code.exe", "main.py — Mark-LVII-main", 7)
        self.pixels = "aaaa"
        self.pos = (100, 200)
        self.bounds = (0, 0, 1920, 1080)
        self.blocked: set[str] = set()
        vision._read_foreground = lambda: self.fg
        vision._read_pixels = lambda: self.pixels
        vision._read_cursor = lambda: self.pos
        vision._read_bounds = lambda: self.bounds
        vision._is_private = (
            lambda app, title: any(b in f"{app} {title}".lower()
                                   for b in self.blocked))
        forget()

    def tearDown(self) -> None:
        vision.stop()
        forget()
        (vision._read_foreground, vision._read_pixels, vision._read_cursor,
         vision._read_bounds, vision._is_private) = self._orig


class SampleTests(_VisionBase):
    def test_first_sample_records_everything(self) -> None:
        snap = vision.sample_once()
        self.assertTrue(snap["available"])
        self.assertEqual(snap["app"], "Code.exe")
        self.assertEqual(snap["title"], "main.py — Mark-LVII-main")
        self.assertEqual(snap["digest"], "aaaa")
        self.assertEqual((snap["cursor"]["x"], snap["cursor"]["y"]), (100, 200))
        self.assertTrue(snap["cursor"]["ok"])
        self.assertEqual(snap["screen"]["width"], 1920)
        self.assertEqual(snap["samples"], 1)
        self.assertFalse(snap["private"])

    def test_no_change_records_no_event(self) -> None:
        vision.sample_once()
        before = len(vision.history(50))
        vision.sample_once()
        snap = vision.snapshot()
        self.assertEqual(snap["samples"], 2)
        self.assertEqual(len(vision.history(50)), before)

    def test_title_change_is_a_title_event(self) -> None:
        vision.sample_once()
        self.fg = ("Code.exe", "other.py — Mark-LVII-main", 7)
        vision.sample_once()
        last = vision.history(1)[0]
        self.assertEqual(last["kind"], "title")
        self.assertEqual(last["prev_title"], "main.py — Mark-LVII-main")
        self.assertEqual(last["title"], "other.py — Mark-LVII-main")

    def test_picture_change_only_is_a_visual_event(self) -> None:
        vision.sample_once()
        self.pixels = "bbbb"
        vision.sample_once()
        last = vision.history(1)[0]
        self.assertEqual(last["kind"], "visual")
        self.assertTrue(last["pixels_changed"])
        self.assertEqual(last["app"], "Code.exe")

    def test_app_switch_is_an_app_event_with_duration(self) -> None:
        vision.sample_once()
        self.fg = ("chrome.exe", "Docs", 11)
        vision.sample_once()
        last = vision.history(1)[0]
        self.assertEqual(last["kind"], "app")
        self.assertEqual(last["prev_app"], "Code.exe")
        self.assertEqual(last["app"], "chrome.exe")
        self.assertGreaterEqual(last["seconds"], 0.0)

    def test_history_is_oldest_first_and_bounded(self) -> None:
        vision.sample_once()
        for i in range(3):
            self.fg = ("Code.exe", f"file{i}.py", 7)
            vision.sample_once()
        rows = vision.history(10)
        self.assertEqual([r["title"] for r in rows][-3:],
                         ["file0.py", "file1.py", "file2.py"])
        self.assertEqual(len(vision.history(2)), 2)
        self.assertEqual(len(vision.history(0)), 0)

    def test_snapshot_recent_and_durations(self) -> None:
        vision.sample_once()
        snap = vision.snapshot(include_recent=True, recent_limit=3)
        self.assertGreaterEqual(snap["unchanged_for"], 0.0)
        self.assertGreaterEqual(snap["in_app_for"], 0.0)
        self.assertTrue(snap["recent"])
        self.assertIn("kind", snap["recent"][-1])


class PrivacyTests(_VisionBase):
    def test_blacklisted_window_is_not_sampled_or_stored(self) -> None:
        self.fg = ("bank.exe", "Online Banking — account", 9)
        self.blocked = {"bank"}
        calls = []
        vision._read_pixels = lambda: calls.append("pixels") or "zzzz"
        snap = vision.sample_once()
        self.assertTrue(snap["private"])
        self.assertEqual(snap["app"], "")
        self.assertEqual(snap["title"], "")
        self.assertEqual(snap["digest"], "")
        self.assertEqual(calls, [])           # not one pixel was grabbed
        last = vision.history(1)[0]
        self.assertEqual(last["kind"], "private")
        self.assertEqual(last["title"], "")
        self.assertEqual(last["app"], "")

    def test_leaving_a_private_window_resumes_sampling(self) -> None:
        self.fg = ("bank.exe", "Online Banking", 9)
        self.blocked = {"bank"}
        vision.sample_once()
        self.fg = ("Code.exe", "main.py", 7)
        snap = vision.sample_once()
        self.assertFalse(snap["private"])
        self.assertEqual(snap["app"], "Code.exe")
        self.assertEqual(vision.history(1)[0]["kind"], "app")

    def test_private_stays_private_without_repeating_events(self) -> None:
        self.fg = ("bank.exe", "Online Banking", 9)
        self.blocked = {"bank"}
        vision.sample_once()
        n = len(vision.history(50))
        vision.sample_once()
        self.assertEqual(len(vision.history(50)), n)
        self.assertTrue(vision.snapshot()["private"])


class CursorAndWaitTests(_VisionBase):
    def test_cursor_reads_live_position(self) -> None:
        self.pos = (640, 480)
        cur = vision.cursor()
        self.assertEqual((cur["ok"], cur["x"], cur["y"]), (True, 640, 480))

    def test_cursor_failure_is_reported_not_raised(self) -> None:
        self.pos = None
        cur = vision.cursor()
        self.assertFalse(cur["ok"])
        self.assertTrue(cur["error"])

    def test_wait_change_returns_when_the_screen_changes(self) -> None:
        vision.sample_once()
        self.pixels = "cccc"
        res = vision.wait_change(timeout_s=1.0, poll_s=0.02)
        self.assertTrue(res["changed"])
        self.assertEqual(res["observation"]["digest"], "cccc")

    def test_wait_change_times_out_cleanly(self) -> None:
        vision.sample_once()
        res = vision.wait_change(timeout_s=0.08, poll_s=0.02)
        self.assertFalse(res["changed"])
        self.assertGreaterEqual(res["waited_s"], 0.04)

    def test_wait_change_handles_bad_arguments(self) -> None:
        vision.sample_once()
        res = vision.wait_change(timeout_s="not-a-number", poll_s=-1)
        self.assertIn("changed", res)
        self.assertIn("observation", res)

    def test_sample_never_raises_when_the_os_read_fails(self) -> None:
        def boom():
            raise RuntimeError("desktop gone")
        vision._read_foreground = boom
        snap = vision.sample_once()
        self.assertIn("samples", snap)

    def test_describe_and_private_sentence(self) -> None:
        vision.sample_once()
        text = vision.describe(include_recent=True)
        self.assertIn("Code.exe", text)
        self.assertIn("main.py", text)
        self.assertEqual(vision.describe(), text.split(" Recent")[0])
        self.fg = ("bank.exe", "Online Banking", 9)
        self.blocked = {"bank"}
        vision.sample_once()
        self.assertIn("private", vision.describe().lower())

    def test_start_and_stop(self) -> None:
        vision.start(interval=0.5)
        try:
            self.assertTrue(vision.running())
            self.assertEqual(vision.interval(), 0.5)
        finally:
            vision.stop()
        self.assertFalse(vision.running())

    def test_interval_is_clamped(self) -> None:
        vision.start(interval=999)
        try:
            self.assertEqual(vision.interval(), vision.MAX_INTERVAL)
        finally:
            vision.stop()


class _WatchBase(unittest.TestCase):
    def setUp(self) -> None:
        self._orig = (
            screenview.look, screenview._foreground,
            vision.snapshot, vision.sample_once, vision.cursor,
            vision.history, vision.wait_change, vision.start, vision.stop,
            vision.running, vision.interval,
        )
        self.look_calls = 0
        self.fg = ("Code.exe", "main.py — Mark-LVII-main")
        self.view = _view([
            _el(1, "button", "Save", 100, 100),
            _el(2, "button", "Cancel", 220, 100),
            _el(3, "edit", "Search", 300, 10, value="hello"),
            _el(4, "text", "Welcome back"),
        ])

        def fake_look(*_a, **_k):
            self.look_calls += 1
            return self.view

        screenview.look = fake_look
        screenview._foreground = lambda: (self.fg[0], self.fg[1], 42, 1)
        self._snap = {
            "available": True, "private": False, "app": "Code.exe",
            "title": "main.py — Mark-LVII-main", "digest": "aaaa",
            "screen": {"left": 0, "top": 0, "width": 1920, "height": 1080},
            "in_app_for": 12.0, "unchanged_for": 3.0, "samples": 9,
        }
        vision.snapshot = lambda *a, **k: dict(self._snap)
        self.sample_calls = 0

        def fake_sample():
            self.sample_calls += 1
            return dict(self._snap)

        vision.sample_once = fake_sample
        vision.cursor = lambda: {"ok": True, "x": 640, "y": 480, "error": ""}
        vision.history = lambda limit=10: [
            {"ts": time.time() - 5, "kind": "app", "app": "Code.exe",
             "title": "main.py", "prev_app": "chrome.exe",
             "prev_title": "Docs", "seconds": 30.0,
             "pixels_changed": True},
        ][:limit]
        vision.wait_change = lambda timeout_s=5.0: {
            "changed": True, "waited_s": 1.25,
            "observation": dict(self._snap),
        }
        self.started = []
        self.stopped = []
        vision.start = lambda interval=None: self.started.append(interval) or True
        vision.stop = lambda: self.stopped.append(True)
        vision.running = lambda: True
        vision.interval = lambda: 2.5
        _screen.forget()

    def tearDown(self) -> None:
        (screenview.look, screenview._foreground,
         vision.snapshot, vision.sample_once, vision.cursor,
         vision.history, vision.wait_change, vision.start, vision.stop,
         vision.running, vision.interval) = self._orig
        _screen.forget()


class ToolTests(_WatchBase):
    def test_metadata(self) -> None:
        tool = mod.TOOL
        self.assertEqual(tool["name"], "screen_watch")
        self.assertIs(tool["handler"], mod.screen_watch)
        self.assertEqual(tool["tier"], "core")
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertEqual(tool["parameters"]["required"], [])
        self.assertEqual(set(tool["parameters"]["properties"]["action"]["enum"]),
                         set(mod._ACTIONS))

    def test_now_returns_observation_payload(self) -> None:
        out = mod.screen_watch({})
        self.assertTrue(out.startswith(_OPEN))
        data = _payload(out)
        self.assertEqual(data["app"], "Code.exe")
        self.assertEqual(data["window_title"], "main.py — Mark-LVII-main")
        self.assertEqual(data["cursor"], {"x": 640, "y": 480})
        self.assertEqual(data["screen"]["width"], 1920)
        self.assertTrue(data["sampling"]["running"])
        self.assertEqual(data["unchanged_for_s"], 3.0)
        self.assertEqual(self.sample_calls, 0)

    def test_now_refresh_takes_a_fresh_sample(self) -> None:
        mod.screen_watch({"action": "now", "refresh": True})
        self.assertEqual(self.sample_calls, 1)

    def test_now_when_private(self) -> None:
        self._snap.update({"private": True, "app": "", "title": ""})
        data = _payload(mod.screen_watch({}))
        self.assertTrue(data["private"])

    def test_history_returns_events_with_age(self) -> None:
        data = _payload(mod.screen_watch({"action": "history", "limit": 5}))
        self.assertEqual(data["count"], 1)
        ev = data["events"][0]
        self.assertEqual(ev["kind"], "app")
        self.assertEqual(ev["prev_app"], "chrome.exe")
        self.assertIsNotNone(ev["seconds_ago"])

    def test_wait_reports_change(self) -> None:
        data = _payload(mod.screen_watch({"action": "wait", "seconds": 2}))
        self.assertTrue(data["changed"])
        self.assertEqual(data["waited_s"], 1.25)
        self.assertNotIn("hint", data)

    def test_wait_reports_no_change_hint(self) -> None:
        vision.wait_change = lambda timeout_s=5.0: {
            "changed": False, "waited_s": 2.0,
            "observation": dict(self._snap),
        }
        data = _payload(mod.screen_watch({"action": "wait", "seconds": 2}))
        self.assertFalse(data["changed"])
        self.assertIn("did not change", data["hint"])

    def test_cursor_action(self) -> None:
        out = mod.screen_watch({"action": "cursor"})
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("x=640", out)
        self.assertIn("y=480", out)

    def test_cursor_failure(self) -> None:
        vision.cursor = lambda: {"ok": False, "x": 0, "y": 0,
                                 "error": "no pointer"}
        out = mod.screen_watch({"action": "cursor"})
        self.assertIn("status=failed", out)
        self.assertIn("no pointer", out)

    def test_start_and_stop(self) -> None:
        out = mod.screen_watch({"action": "start", "interval": 4})
        self.assertTrue(out.startswith("status=done"))
        self.assertEqual(self.started, [4])
        out = mod.screen_watch({"action": "stop"})
        self.assertTrue(out.startswith("status=done"))
        self.assertEqual(self.stopped, [True])

    def test_read_returns_untrusted_text_and_remembers_the_view(self) -> None:
        out = mod.screen_watch({"action": "read"})
        self.assertTrue(out.startswith(_OPEN))
        self.assertIn("[button] Save", out)
        self.assertIn("hello", out)
        self.assertIn("Code.exe", out)
        entry = _screen.last()
        self.assertIsNotNone(entry)
        self.assertIs(entry[0], self.view)

    def test_read_degraded_view_reports_reason(self) -> None:
        self.view = _view(degraded=True, reason="no accessibility data")
        out = mod.screen_watch({"action": "read"})
        self.assertIn("No controls could be read", out)
        self.assertIn("no accessibility data", out)

    def test_search_returns_ids_and_coordinates(self) -> None:
        out = mod.screen_watch({"action": "search", "query": "save"})
        data = _payload(out)
        self.assertEqual(data["found"], 1)
        match = data["matches"][0]
        self.assertEqual(match["id"], 1)
        self.assertEqual(match["role"], "button")
        self.assertEqual((match["x"], match["y"]), (150, 115))
        self.assertIs(_screen.last()[0], self.view)

    def test_search_no_match_gives_a_hint(self) -> None:
        data = _payload(mod.screen_watch({"action": "search",
                                          "query": "zzzz-not-there"}))
        self.assertEqual(data["found"], 0)
        self.assertEqual(data["matches"], [])
        self.assertIn("screen_process", data["hint"])

    def test_search_without_query_is_refused(self) -> None:
        out = mod.screen_watch({"action": "search"})
        self.assertIn("status=failed", out)
        self.assertIn("query", out)
        self.assertEqual(self.look_calls, 0)

    def test_private_window_refuses_read_and_search(self) -> None:
        from core import privacy
        orig = privacy.is_private
        privacy.is_private = lambda app, title="", extra=None: True
        try:
            out = mod.screen_watch({"action": "read"})
            self.assertIn("status=failed", out)
            out = mod.screen_watch({"action": "search", "query": "save"})
            self.assertIn("status=failed", out)
            self.assertEqual(self.look_calls, 0)
        finally:
            privacy.is_private = orig

    def test_unknown_action_is_refused(self) -> None:
        out = mod.screen_watch({"action": "teleport"})
        self.assertIn("status=failed", out)
        self.assertIn("screen_watch", out)

    def test_never_raises(self) -> None:
        def boom(*_a, **_k):
            raise RuntimeError("desktop gone")
        screenview.look = boom
        out = mod.screen_watch({"action": "read"})
        self.assertIn("status=failed", out)
        self.assertIn("desktop gone", out)
        out = mod.screen_watch(None)
        self.assertTrue(out.startswith(_OPEN))
        out = mod.screen_watch(["x"])
        self.assertTrue(out.startswith(_OPEN))


if __name__ == "__main__":
    unittest.main()
