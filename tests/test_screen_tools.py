"""actions/screen_look.py + actions/screen_act.py — the eyes and the hands.

No real desktop is touched here. A fake View is fed to screen_look and a fake
screenact records what screen_act asks it to do. What is pinned is the plumbing
between them: element ids surviving from look to act, the staleness refusals
that stop a click landing on a screen that has moved, filtering, untrusted
wrapping, and the outcome vocabulary the model reads back.
"""
from __future__ import annotations

import json
import time
import unittest

from actions import _screen
from actions import screen_act as act_mod
from actions import screen_look as look_mod
from core import screenview
from core.screenact import Act, Point

_OPEN = "<<<UNTRUSTED source=screen>>>\n"
_CLOSE = "\n<<<END UNTRUSTED>>>"


def _el(eid, role, name, left=0, top=0, width=100, height=30, *,
        value="", enabled=True, protected=False):
    return screenview.Element(
        eid=eid, role=role, name=name, value=value,
        left=left, top=top, width=width, height=height,
        enabled=enabled, protected=protected,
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
    """The JSON inside an untrusted wrapper, with any leading note skipped."""
    start = result.index(_OPEN) + len(_OPEN)
    end = result.rindex(_CLOSE)
    return json.loads(result[start:end])


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._orig = (
            screenview.look, screenview.wait_stable, screenview._foreground,
        )
        self.look_calls = 0
        self.stable_calls = 0
        self.fg = ("Code.exe", "main.py — Mark-LVII-main")
        self.view = _view([
            _el(1, "button", "Save", 100, 100),
            _el(2, "button", "Cancel", 220, 100),
            _el(3, "edit", "Search", 300, 10, value="hello"),
            _el(4, "text", "Welcome back"),
            _el(5, "button", "Delete", enabled=False),
            _el(6, "tab", "Home", 10, 10),
        ])

        def fake_look(*_a, **_k):
            self.look_calls += 1
            return self.view

        def fake_stable(**_k):
            self.stable_calls += 1
            return self.view

        screenview.look = fake_look
        screenview.wait_stable = fake_stable
        screenview._foreground = lambda: (self.fg[0], self.fg[1], 42, 1)
        _screen.forget()

    def tearDown(self) -> None:
        (screenview.look, screenview.wait_stable,
         screenview._foreground) = self._orig
        _screen.forget()


class LookTests(_Base):
    def test_metadata(self) -> None:
        self.assertEqual(look_mod.TOOL["name"], "screen_look")
        self.assertIs(look_mod.TOOL["handler"], look_mod.screen_look)
        self.assertEqual(look_mod.TOOL["parameters"]["type"], "OBJECT")
        self.assertEqual(look_mod.TOOL["parameters"]["required"], [])
        self.assertEqual(look_mod.TOOL["tier"], "core")

    def test_look_returns_untrusted_wrapped_json(self) -> None:
        out = look_mod.screen_look({})
        self.assertTrue(out.startswith(_OPEN), out[:40])
        self.assertTrue(out.endswith(_CLOSE))
        data = _payload(out)
        self.assertEqual(data["app"], "Code.exe")
        self.assertEqual(data["window_title"], "main.py — Mark-LVII-main")
        self.assertEqual(data["perception"], "uia")
        self.assertEqual([e["id"] for e in data["elements"]],
                         [1, 2, 3, 4, 5, 6])
        self.assertEqual(data["open_windows"][0],
                         {"app": "Code.exe", "title": "main.py — Mark-LVII-main"})

    def test_look_remembers_the_view_for_the_next_action(self) -> None:
        look_mod.screen_look({})
        entry = _screen.last()
        self.assertIsNotNone(entry)
        self.assertIs(entry[0], self.view)

    def test_query_filters_to_matching_controls(self) -> None:
        out = look_mod.screen_look({"query": "save"})
        data = _payload(out)
        self.assertFalse(out.startswith("(No "))
        self.assertEqual([e["id"] for e in data["elements"]], [1])

    def test_query_matches_among_filtered_results_by_role(self) -> None:
        out = look_mod.screen_look({"query": "Home", "role": "tab"})
        self.assertEqual([e["id"] for e in _payload(out)["elements"]], [6])

    def test_a_query_with_no_matches_says_so_and_shows_the_window(self) -> None:
        out = look_mod.screen_look({"query": "zzzz-not-there"})
        self.assertTrue(out.startswith("(No "), out[:60])
        self.assertIn("showing the whole window instead", out)
        data = _payload(out)
        self.assertEqual(len(data["elements"]), 6)

    def test_role_filter_and_interactive_only(self) -> None:
        out = look_mod.screen_look({"role": "edit"})
        self.assertEqual([e["id"] for e in _payload(out)["elements"]], [3])

        out = look_mod.screen_look({"interactive_only": True})
        ids = [e["id"] for e in _payload(out)["elements"]]
        self.assertEqual(ids, [1, 2, 3, 6])       # no text label, no disabled

    def test_role_aliases_are_understood(self) -> None:
        out = look_mod.screen_look({"role": "textbox"})
        self.assertEqual([e["id"] for e in _payload(out)["elements"]], [3])
        out = look_mod.screen_look({"role": "push button"})
        ids = [e["id"] for e in _payload(out)["elements"]]
        self.assertEqual(ids, [1, 2, 5])

    def test_max_elements_caps_the_payload_and_reports_omitted(self) -> None:
        data = _payload(look_mod.screen_look({"max_elements": 2}))
        self.assertEqual(len(data["elements"]), 2)
        self.assertEqual(data["elements_omitted"], 4)

    def test_max_elements_is_clamped(self) -> None:
        data = _payload(look_mod.screen_look({"max_elements": 0}))
        self.assertEqual(len(data["elements"]), 1)
        data = _payload(look_mod.screen_look({"max_elements": 999999}))
        self.assertEqual(len(data["elements"]), 6)

    def test_degraded_empty_view_still_lists_open_windows(self) -> None:
        self.view = _view(
            degraded=True, source="self",
            reason="the assistant's own window is in front",
            windows=[("chrome.exe", "Docs"), ("explorer.exe", "Downloads")],
        )
        out = look_mod.screen_look({})
        self.assertTrue(out.startswith("(No controls could be read"), out[:80])
        data = _payload(out)
        self.assertTrue(data["degraded"])
        self.assertIn("own window", data["degraded_reason"])
        self.assertEqual(len(data["open_windows"]), 2)

    def test_wait_stable_is_used_when_requested(self) -> None:
        look_mod.screen_look({"wait_stable": True})
        self.assertEqual(self.stable_calls, 1)
        self.assertEqual(self.look_calls, 0)
        look_mod.screen_look({})
        self.assertEqual(self.look_calls, 1)

    def test_look_never_raises(self) -> None:
        def boom(*_a, **_k):
            raise RuntimeError("desktop gone")
        screenview.look = boom
        out = look_mod.screen_look({})
        self.assertIn("status=failed", out)
        self.assertIn("desktop gone", out)
        self.assertIn("did NOT happen", out)

    def test_parameters_may_be_none_or_wrong_type(self) -> None:
        self.assertIn("elements", _payload(look_mod.screen_look(None)))
        self.assertIn("elements", _payload(look_mod.screen_look(["x"])))


class _FakeAct:
    """Records every core.screenact call. Each returns a successful Act."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.fail: dict[str, str] = {}
        self.warnings: list[str] = []

    def _result(self, action, target, point):
        if action in self.fail:
            return Act(ok=False, action=action, error=self.fail[action],
                       target=str(getattr(target, "label", target or "")))
        label = str(getattr(target, "label", target or ""))
        origin = getattr(target, "origin", "element" if hasattr(target, "eid") else "vision")
        return Act(ok=True, action=action, target=label, origin=origin,
                   point=point, detail="ok", warnings=list(self.warnings))

    def click(self, target, *, button="left", clicks=1, expect_process=""):
        self.calls.append(("click", target, button, clicks))
        point = target.center if hasattr(target, "center") else (target.x, target.y)
        action = "click" if button != "right" else "right_click"
        if clicks == 2:
            action = "double_click"
        return self._result(action, target, point)

    def hover(self, target):
        self.calls.append(("hover", target))
        point = target.center if hasattr(target, "center") else (target.x, target.y)
        return self._result("hover", target, point)

    def drag(self, start, end, *, duration=0.45):
        self.calls.append(("drag", start, end, duration))
        point = start.center if hasattr(start, "center") else (start.x, start.y)
        return self._result("drag", start, point)

    def type_text(self, text, *, target=None, clear_first=False):
        self.calls.append(("type", text, target, clear_first))
        point = (0, 0)
        if target is not None and hasattr(target, "center"):
            point = target.center
        return self._result("type", target, point)

    def press(self, keys, *, presses=1):
        self.calls.append(("press", keys, presses))
        return self._result("press", None, (0, 0))

    def scroll(self, direction="down", amount=3, *, target=None):
        self.calls.append(("scroll", direction, amount, target))
        return self._result("scroll", target, (0, 0))

    def focus_app(self, name):
        self.calls.append(("focus", name))
        return self._result("focus", name, (0, 0))


class ActTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.fake = _FakeAct()
        self._orig_act = {
            name: getattr(act_mod.screenact, name)
            for name in ("click", "hover", "drag", "type_text", "press",
                         "scroll", "focus_app")
        }
        for name in self._orig_act:
            setattr(act_mod.screenact, name, getattr(self.fake, name))

    def tearDown(self) -> None:
        for name, fn in self._orig_act.items():
            setattr(act_mod.screenact, name, fn)
        super().tearDown()

    def _remember(self) -> None:
        _screen.remember(self.view)

    def test_metadata(self) -> None:
        tool = act_mod.TOOL
        self.assertEqual(tool["name"], "screen_act")
        self.assertIs(tool["handler"], act_mod.screen_act)
        self.assertEqual(tool["parameters"]["required"], ["action"])
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertEqual(set(tool["parameters"]["properties"]["action"]["enum"]),
                         {"click", "double_click", "right_click", "hover",
                          "drag", "type", "press", "scroll", "focus"})
        self.assertEqual(tool["tier"], "core")

    def test_click_by_id_uses_the_remembered_element(self) -> None:
        self._remember()
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertEqual(len(self.fake.calls), 1)
        kind, target, button, clicks = self.fake.calls[0]
        self.assertEqual((kind, button, clicks), ("click", "left", 1))
        self.assertEqual(target.eid, 1)
        self.assertIn("status=unverified", out)
        self.assertIn("action=click", out)
        self.assertIn('target="Save"', out)
        self.assertIn("call screen_look to confirm", out)
        self.assertNotIn("did NOT happen", out)

    def test_double_and_right_click_map_to_the_right_gestures(self) -> None:
        self._remember()
        act_mod.screen_act({"action": "double_click", "id": 1})
        self.assertEqual(self.fake.calls[-1], ("click", self.view.by_id(1),
                                               "left", 2))
        act_mod.screen_act({"action": "right_click", "id": 2})
        self.assertEqual(self.fake.calls[-1], ("click", self.view.by_id(2),
                                               "right", 1))

    def test_drag_uses_the_start_element_and_a_coordinate_drop(self) -> None:
        self._remember()
        out = act_mod.screen_act({"action": "drag", "id": 1,
                                  "to_x": 300, "to_y": 200})
        self.assertEqual(len(self.fake.calls), 1)
        kind, start, end, duration = self.fake.calls[0]
        self.assertEqual(kind, "drag")
        self.assertIs(start, self.view.by_id(1))
        self.assertIsInstance(end, Point)
        self.assertEqual((end.x, end.y, end.origin), (300, 200, "vision"))
        self.assertEqual(duration, 0.45)
        self.assertIn("status=unverified", out)
        self.assertIn("action=drag", out)

    def test_drag_to_another_element_id_uses_the_remembered_view(self) -> None:
        self._remember()
        act_mod.screen_act({"action": "drag", "id": 1, "to_id": 2,
                            "duration": 1.2})
        kind, start, end, duration = self.fake.calls[-1]
        self.assertIs(start, self.view.by_id(1))
        self.assertIs(end, self.view.by_id(2))
        self.assertEqual(duration, 1.2)

    def test_drag_to_a_named_target_reads_the_screen_fresh(self) -> None:
        act_mod.screen_act({"action": "drag", "target": "Save",
                            "to_target": "Cancel"})
        self.assertGreaterEqual(self.look_calls, 1)
        kind, start, end, _duration = self.fake.calls[-1]
        self.assertEqual(kind, "drag")
        self.assertEqual(start.label, "Save")
        self.assertEqual(end.label, "Cancel")

    def test_drag_without_a_drop_point_is_refused(self) -> None:
        self._remember()
        out = act_mod.screen_act({"action": "drag", "id": 1})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("status=failed", out)
        self.assertIn("no drop point", out)

    def test_drag_with_only_one_drop_coordinate_is_refused(self) -> None:
        self._remember()
        out = act_mod.screen_act({"action": "drag", "id": 1, "to_x": 10})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("both to_x and to_y", out)

    def test_hover_uses_hover(self) -> None:
        self._remember()
        out = act_mod.screen_act({"action": "hover", "id": 2})
        self.assertEqual(self.fake.calls[-1], ("hover", self.view.by_id(2)))
        self.assertIn("action=hover", out)

    def test_click_without_a_target_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "click"})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("status=failed", out)
        self.assertIn("did NOT happen", out)

    def test_id_without_a_prior_look_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("screen_look", out)
        self.assertIn("status=failed", out)

    def test_an_id_not_in_the_remembered_view_is_refused(self) -> None:
        self._remember()
        out = act_mod.screen_act({"action": "click", "id": 99})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("not in the last screen reading", out)

    def test_a_non_numeric_id_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "click", "id": "Save"})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("must be a number", out)

    def test_a_changed_foreground_window_refuses_the_old_id(self) -> None:
        self._remember()
        self.fg = ("chrome.exe", "Something else")
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("changed", out)
        self.assertIn("screen_look again", out)

    def test_an_old_reading_in_the_same_window_is_rematched_by_label(self) -> None:
        self._remember()
        view, _stamp = _screen.last()
        _screen._last = (view, time.monotonic() - 120)
        moved = _el(9, "button", "Save", 500, 400)       # centre (550, 415)
        self.view = _view([_el(8, "text", "Something"), moved])
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertEqual(self.look_calls, 1)
        self.assertEqual(len(self.fake.calls), 1)
        target = self.fake.calls[0][1]
        self.assertIs(target, moved)
        self.assertIn("at=550,415", out)
        self.assertIs(_screen.last()[0], self.view)

    def test_an_old_reading_whose_control_vanished_is_refused(self) -> None:
        self._remember()
        view, _stamp = _screen.last()
        _screen._last = (view, time.monotonic() - 120)
        self.view = _view([_el(9, "button", "Cancel", 500, 400)])
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("not there now", out)
        self.assertIn("Call screen_look again", out)

    def test_target_text_reads_the_screen_fresh(self) -> None:
        out = act_mod.screen_act({"action": "click", "target": "Save"})
        self.assertEqual(self.look_calls, 1)
        self.assertIs(self.fake.calls[0][1], self.view.by_id(1))
        self.assertIn('target="Save"', out)
        self.assertIs(_screen.last()[0], self.view)

    def test_unknown_target_text_is_refused_with_a_hint(self) -> None:
        out = act_mod.screen_act({"action": "click", "target": "Publish"})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("Nothing on screen matches", out)
        self.assertIn("Call screen_look", out)
        self.assertIn("status=failed", out)

    def test_role_narrows_a_text_lookup(self) -> None:
        dup = _view([
            _el(1, "button", "Open", 0, 0),
            _el(2, "link", "Open", 300, 0),
        ])
        self.view = dup
        act_mod.screen_act({"action": "click", "target": "Open", "role": "link"})
        self.assertIs(self.fake.calls[0][1], dup.by_id(2))

    def test_coordinates_become_a_vision_point(self) -> None:
        out = act_mod.screen_act({"action": "click", "x": 10, "y": 20})
        self.assertEqual(self.look_calls, 0)
        target = self.fake.calls[0][1]
        self.assertIsInstance(target, Point)
        self.assertEqual((target.x, target.y, target.origin),
                         (10, 20, "vision"))
        self.assertIn("via=vision", out)
        self.assertIn("at=10,20", out)

    def test_x_without_y_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "click", "x": 10})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("both x and y", out)

    def test_type_into_focused_field_and_into_a_named_field(self) -> None:
        out = act_mod.screen_act({"action": "type", "text": "hello world"})
        self.assertEqual(self.fake.calls[-1], ("type", "hello world", None, False))
        self.assertIn("action=type", out)

        self._remember()
        act_mod.screen_act({"action": "type", "id": 3, "text": "abc",
                            "clear_first": True})
        self.assertEqual(self.fake.calls[-1],
                         ("type", "abc", self.view.by_id(3), True))

    def test_type_with_nothing_to_type_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "type", "text": "   "})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("no text to type", out)

    def test_press_uses_keys_and_presses(self) -> None:
        out = act_mod.screen_act({"action": "press", "keys": "ctrl+s",
                                  "presses": 2})
        self.assertEqual(self.fake.calls[-1], ("press", "ctrl+s", 2))
        self.assertIn("action=press", out)
        act_mod.screen_act({"action": "press", "key": "enter"})
        self.assertEqual(self.fake.calls[-1], ("press", "enter", 1))

    def test_press_without_keys_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "press"})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("no key was given", out)

    def test_scroll_defaults_clamps_and_optional_target(self) -> None:
        act_mod.screen_act({"action": "scroll"})
        self.assertEqual(self.fake.calls[-1], ("scroll", "down", 3, None))
        act_mod.screen_act({"action": "scroll", "direction": "up",
                            "amount": 99})
        self.assertEqual(self.fake.calls[-1], ("scroll", "up", 20, None))
        act_mod.screen_act({"action": "scroll", "direction": "sideways",
                            "amount": 0})
        self.assertEqual(self.fake.calls[-1], ("scroll", "down", 1, None))
        self._remember()
        act_mod.screen_act({"action": "scroll", "id": 1, "direction": "down"})
        self.assertEqual(self.fake.calls[-1],
                         ("scroll", "down", 3, self.view.by_id(1)))

    def test_focus_uses_the_application_name(self) -> None:
        out = act_mod.screen_act({"action": "focus", "target": "Chrome"})
        self.assertEqual(self.fake.calls[-1], ("focus", "Chrome"))
        self.assertEqual(self.look_calls, 0)       # not an element lookup
        self.assertIn("action=focus", out)

    def test_focus_without_a_name_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "focus"})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("no application was named", out)

    def test_unknown_action_is_refused(self) -> None:
        out = act_mod.screen_act({"action": "teleport"})
        self.assertEqual(self.fake.calls, [])
        self.assertIn("unknown screen action", out)

    def test_a_refusal_from_screenact_becomes_an_outcome_failure(self) -> None:
        self.fake.fail["click"] = ("that control is disabled, so clicking it "
                                   "would do nothing")
        self._remember()
        out = act_mod.screen_act({"action": "click", "id": 5})
        self.assertIn("status=failed", out)
        self.assertIn("disabled", out)
        self.assertIn("did NOT happen", out)
        self.assertIn("target=Delete", out)

    def test_warnings_from_screenact_are_carried_to_the_model(self) -> None:
        self.fake.warnings = ["the window at that point belongs to Other.exe"]
        self._remember()
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertIn("warning=the window at that point belongs to Other.exe", out)

    def test_screen_act_never_raises(self) -> None:
        def boom(*_a, **_k):
            raise RuntimeError("pyautogui exploded")
        act_mod.screenact.click = boom
        self._remember()
        out = act_mod.screen_act({"action": "click", "id": 1})
        self.assertIn("status=failed", out)
        self.assertIn("pyautogui exploded", out)
        self.assertIn("did NOT happen", out)

        self.assertIn("status=failed", act_mod.screen_act(None))
        self.assertIn("status=failed", act_mod.screen_act({"action": ""}))


class _FakePlayer:
    def __init__(self, events=None, fail=False):
        self.targets: list[tuple] = []
        self._events = events
        self._fail = fail

    def cursor_target(self, x, y, caption=""):
        if self._fail:
            raise RuntimeError("no hud")
        self.targets.append((x, y, caption))
        if self._events is not None:
            self._events.append(("intent", x, y, caption))


class IntentTests(_Base):
    """player.cursor_target() is told where the hands are about to land."""

    def setUp(self) -> None:
        super().setUp()
        self.fake = _FakeAct()
        self._orig_act = {
            name: getattr(act_mod.screenact, name)
            for name in ("click", "hover", "drag", "type_text", "press",
                         "scroll", "focus_app")
        }
        for name in self._orig_act:
            setattr(act_mod.screenact, name, getattr(self.fake, name))

    def tearDown(self) -> None:
        for name, fn in self._orig_act.items():
            setattr(act_mod.screenact, name, fn)
        super().tearDown()

    def test_click_shows_the_marker_at_the_element_centre(self) -> None:
        player = _FakePlayer()
        _screen.remember(self.view)
        out = act_mod.screen_act({"action": "click", "id": 1}, player=player)
        # Save is at (100, 100) 100x30 -> centre (150, 115)
        self.assertEqual(player.targets, [(150, 115, "click Save")])
        self.assertIn("status=unverified", out)

    def test_gesture_captions_read_naturally(self) -> None:
        player = _FakePlayer()
        _screen.remember(self.view)
        act_mod.screen_act({"action": "double_click", "id": 1}, player=player)
        act_mod.screen_act({"action": "right_click", "id": 2}, player=player)
        act_mod.screen_act({"action": "hover", "id": 2}, player=player)
        self.assertEqual(player.targets, [
            (150, 115, "double click Save"),
            (270, 115, "right click Cancel"),
            (270, 115, "hover Cancel"),
        ])

    def test_type_and_scroll_show_a_marker_only_when_targeted(self) -> None:
        player = _FakePlayer()
        act_mod.screen_act({"action": "type", "text": "hi"}, player=player)
        self.assertEqual(player.targets, [])
        _screen.remember(self.view)
        act_mod.screen_act({"action": "type", "id": 3, "text": "hi"},
                           player=player)
        # edit Search is at (300, 10) 100x30 -> centre (350, 25)
        self.assertEqual(player.targets, [(350, 25, "type Search")])
        act_mod.screen_act({"action": "scroll", "direction": "down"},
                           player=player)
        self.assertEqual(len(player.targets), 1)
        act_mod.screen_act({"action": "scroll", "id": 1}, player=player)
        self.assertEqual(player.targets[-1], (150, 115, "scroll Save"))

    def test_press_and_focus_show_no_marker(self) -> None:
        player = _FakePlayer()
        act_mod.screen_act({"action": "press", "keys": "enter"}, player=player)
        act_mod.screen_act({"action": "focus", "target": "Chrome"},
                           player=player)
        self.assertEqual(player.targets, [])

    def test_coordinates_marker_and_no_caption_for_plain_points(self) -> None:
        player = _FakePlayer()
        act_mod.screen_act({"action": "click", "x": 10, "y": 20},
                           player=player)
        self.assertEqual(player.targets, [(10, 20, "click")])

    def test_marker_is_shown_before_the_action_happens(self) -> None:
        events: list[tuple] = []
        player = _FakePlayer(events=events)

        def click(target, **kw):
            events.append(("click",))
            return Act(ok=True, action="click", target="Save", detail="at 1,2")

        act_mod.screenact.click = click
        _screen.remember(self.view)
        act_mod.screen_act({"action": "click", "id": 1}, player=player)
        self.assertEqual(events[0], ("intent", 150, 115, "click Save"))
        self.assertEqual(events[1], ("click",))

    def test_missing_or_failing_player_never_blocks_the_action(self) -> None:
        _screen.remember(self.view)
        out = act_mod.screen_act({"action": "click", "id": 1}, player=None)
        self.assertEqual(len(self.fake.calls), 1)
        self.assertIn("status=unverified", out)
        out = act_mod.screen_act({"action": "click", "id": 1},
                                 player=_FakePlayer(fail=True))
        self.assertEqual(len(self.fake.calls), 2)
        self.assertIn("status=unverified", out)
        out = act_mod.screen_act({"action": "click", "id": 1},
                                 player=object())
        self.assertEqual(len(self.fake.calls), 3)
        self.assertIn("status=unverified", out)

    def test_refused_targets_show_no_marker(self) -> None:
        player = _FakePlayer()
        act_mod.screen_act({"action": "click", "id": 99}, player=player)
        self.assertEqual(player.targets, [])
        self.assertEqual(self.fake.calls, [])

    def test_intent_helper_clips_and_flattens_the_caption(self) -> None:
        player = _FakePlayer()
        long_text = "click " + "x" * 200 + "\nnext line"
        act_mod._intent(player, Point(5, 6, label="A\nB"), long_text)
        self.assertEqual(player.targets[0][:2], (5, 6))
        caption = player.targets[0][2]
        self.assertLessEqual(len(caption), 48)
        self.assertNotIn("\n", caption)
        self.assertTrue(caption.startswith("click xxx"))


class RoleTests(unittest.TestCase):
    def test_role_names_are_folded_to_the_viewer_vocabulary(self) -> None:
        self.assertEqual(_screen.normalise_role("Text Box"), "edit")
        self.assertEqual(_screen.normalise_role("text_field"), "edit")
        self.assertEqual(_screen.normalise_role("Menu Item"), "menuitem")
        self.assertEqual(_screen.normalise_role("BTN"), "button")
        self.assertEqual(_screen.normalise_role("hyperlink"), "link")
        self.assertEqual(_screen.normalise_role("dropdown"), "combobox")
        self.assertEqual(_screen.normalise_role("unknownthing"), "unknownthing")
        self.assertEqual(_screen.normalise_role(None), "")
        self.assertEqual(_screen.normalise_role("  "), "")

    def test_has_target_spec_distinguishes_zero_coordinates(self) -> None:
        self.assertFalse(_screen.has_target_spec({}))
        self.assertFalse(_screen.has_target_spec({"action": "click"}))
        self.assertTrue(_screen.has_target_spec({"x": 0, "y": 0}))
        self.assertTrue(_screen.has_target_spec({"id": 0}))
        self.assertTrue(_screen.has_target_spec({"target": "Save"}))


if __name__ == "__main__":
    unittest.main()
