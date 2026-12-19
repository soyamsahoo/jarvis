"""tests/test_cursor.py — motion curve, timing, and yielding to a real hand."""
from __future__ import annotations

import unittest
from unittest import mock

from core import cursor
from core.screenact import Point


class FailSafeException(Exception):
    """Same class name as pyautogui's corner abort, without importing it."""


class FakeDriver:
    def __init__(self, pos=(0, 0), *, deviate_after=None, deviate_to=(500, 500),
                 fail_at=None, failsafe_at=None, position_fails=False):
        self.pos = (int(pos[0]), int(pos[1]))
        self.moves: list[tuple[int, int]] = []
        self.deviate_after = deviate_after
        self.deviate_to = deviate_to
        self.fail_at = fail_at
        self.failsafe_at = failsafe_at
        self.position_fails = position_fails
        self._deviated = False

    def position(self):
        if self.position_fails:
            raise RuntimeError("no pointer")
        return self.pos

    def move_to(self, x, y):
        if self.fail_at is not None and len(self.moves) >= self.fail_at:
            raise RuntimeError("driver broke")
        if self.failsafe_at is not None and len(self.moves) >= self.failsafe_at:
            raise FailSafeException("corner")
        self.moves.append((int(x), int(y)))
        self.pos = (int(x), int(y))
        if (self.deviate_after is not None
                and len(self.moves) >= self.deviate_after
                and not self._deviated):
            self.pos = self.deviate_to
            self._deviated = True


class EaseTests(unittest.TestCase):
    def test_endpoints_and_midpoint(self) -> None:
        self.assertEqual(cursor.ease(0.0), 0.0)
        self.assertEqual(cursor.ease(1.0), 1.0)
        self.assertEqual(cursor.ease(0.5), 0.5)
        self.assertEqual(cursor.ease(-3), 0.0)
        self.assertEqual(cursor.ease(9), 1.0)

    def test_monotonic_and_symmetric(self) -> None:
        values = [cursor.ease(i / 20) for i in range(21)]
        self.assertEqual(values, sorted(values))
        for i in range(21):
            self.assertAlmostEqual(values[i], 1.0 - values[20 - i], places=9)

    def test_slow_at_the_ends(self) -> None:
        # Half the distance is covered well before half the time, because the
        # ends of the curve move slowly.
        self.assertLess(cursor.ease(0.25), 0.25)
        self.assertGreater(cursor.ease(0.75), 0.75)

    def test_bad_values(self) -> None:
        self.assertEqual(cursor.ease("nope"), 0.0)
        self.assertEqual(cursor.ease(None), 0.0)


class TimingTests(unittest.TestCase):
    def test_duration_scales_and_clamps(self) -> None:
        self.assertEqual(cursor.duration_for(0), 0.0)
        self.assertEqual(cursor.duration_for("x"), 0.0)
        self.assertEqual(cursor.duration_for(10), cursor.MIN_DURATION)
        self.assertEqual(cursor.duration_for(100_000), cursor.MAX_DURATION)
        mid1 = cursor.duration_for(300)
        mid2 = cursor.duration_for(900)
        self.assertLess(mid1, mid2)
        self.assertGreater(mid1, cursor.MIN_DURATION)
        self.assertLess(mid2, cursor.MAX_DURATION)

    def test_duration_custom_bounds(self) -> None:
        self.assertEqual(cursor.duration_for(100, minimum=0.5, maximum=2.0), 0.5)
        self.assertAlmostEqual(
            cursor.duration_for(5000, minimum=0.5, maximum=2.0),
            cursor.BASE_DURATION + 5000 * cursor.SECONDS_PER_PIXEL)
        self.assertEqual(cursor.duration_for(200_000, minimum=0.5, maximum=2.0),
                         2.0)

    def test_steps_scale_and_clamp(self) -> None:
        self.assertEqual(cursor.steps_for(0), cursor.MIN_STEPS)
        self.assertEqual(cursor.steps_for(10), cursor.MIN_STEPS)
        self.assertEqual(cursor.steps_for(100_000), cursor.MAX_STEPS)
        self.assertTrue(cursor.MIN_STEPS <= cursor.steps_for(500) <= cursor.MAX_STEPS)
        self.assertEqual(cursor.steps_for("x"), cursor.MIN_STEPS)
        self.assertEqual(cursor.steps_for(100, minimum=20, maximum=30), 20)
        self.assertEqual(cursor.steps_for(100, minimum=40, maximum=60), 36)


class ArcTests(unittest.TestCase):
    def test_ends_exactly_at_target(self) -> None:
        pts = cursor.arc_points((10, 20), (910, 620))
        self.assertEqual(pts[-1], (910, 620))
        self.assertNotIn((10, 20), pts)
        self.assertTrue(all(isinstance(x, int) and isinstance(y, int)
                            for x, y in pts))
        self.assertTrue(cursor.MIN_STEPS <= len(pts) <= cursor.MAX_STEPS)

    def test_same_point(self) -> None:
        self.assertEqual(cursor.arc_points((5, 5), (5, 5)), [(5, 5)])

    def test_shallow_arc_is_not_a_straight_line(self) -> None:
        pts = cursor.arc_points((0, 0), (1000, 0))
        self.assertEqual(pts[-1], (1000, 0))
        ys = [y for _, y in pts]
        self.assertTrue(any(y != 0 for y in ys), ys)
        self.assertLessEqual(max(abs(y) for y in ys), cursor.ARC_MAX)

    def test_zero_bend_is_straight_and_eased(self) -> None:
        pts = cursor.arc_points((0, 0), (1000, 0), steps=10, bend=0)
        self.assertEqual(len(pts), 10)
        self.assertEqual(pts[-1], (1000, 0))
        self.assertTrue(all(y == 0 for _, y in pts))
        xs = [x for x, _ in pts]
        self.assertEqual(xs, sorted(xs))
        # the first sample is closer to the start than to the end (eased out)
        self.assertLess(xs[0], 1000 / 10)

    def test_perpendicular_bulge_on_vertical_move(self) -> None:
        pts = cursor.arc_points((0, 0), (0, 1000), steps=10, bend=40)
        self.assertEqual(pts[-1], (0, 1000))
        self.assertLess(min(x for x, _ in pts), 0)

    def test_steps_are_clamped_and_rounded(self) -> None:
        self.assertEqual(len(cursor.arc_points((0, 0), (100, 0), steps=999)), 36)
        self.assertEqual(len(cursor.arc_points((0, 0), (100, 0), steps=1)), 1)
        self.assertEqual(cursor.arc_points((0.4, 0.6), (5.5, 7.2))[-1], (6, 7))

    def test_deterministic(self) -> None:
        a = cursor.arc_points((3, 9), (400, 300))
        b = cursor.arc_points((3, 9), (400, 300))
        self.assertEqual(a, b)

    def test_bad_bend_is_ignored(self) -> None:
        pts = cursor.arc_points((0, 0), (100, 0), bend="wide")
        self.assertEqual(pts[-1], (100, 0))


class GlideTests(unittest.TestCase):
    def _clock(self):
        t = [0.0]
        sleeps: list[float] = []

        def sleep(s):
            sleeps.append(s)
            t[0] += s

        return lambda: t[0], sleep, sleeps

    def test_successful_glide_reaches_and_times_target(self) -> None:
        drv = FakeDriver((100, 100))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(500, 100, driver=drv, clock=clock, sleep=sleep)
        self.assertTrue(mv.ok)
        self.assertFalse(mv.cancelled)
        self.assertEqual(mv.start, (100, 100))
        self.assertEqual(mv.end, (500, 100))
        self.assertEqual(mv.planned, (500, 100))
        self.assertEqual(drv.pos, (500, 100))
        self.assertEqual(mv.steps, len(drv.moves))
        self.assertTrue(all(s > 0 for s in sleeps))
        # total scheduled sleep is just under the planned duration
        self.assertAlmostEqual(mv.duration + sleeps[-1], cursor.duration_for(400),
                               delta=0.06)
        self.assertGreater(mv.duration, 0.05)
        self.assertLessEqual(mv.duration, cursor.duration_for(400))

    def test_explicit_duration_is_respected(self) -> None:
        drv = FakeDriver((0, 0))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(300, 0, duration=0.3, steps=10, driver=drv,
                          clock=clock, sleep=sleep)
        self.assertTrue(mv.ok)
        self.assertEqual(len(drv.moves), 10)
        self.assertEqual(len(sleeps), 9)
        self.assertAlmostEqual(sum(sleeps), 0.27, places=6)
        self.assertAlmostEqual(mv.duration, 0.27, places=6)

    def test_same_position_is_one_move_no_sleep(self) -> None:
        drv = FakeDriver((42, 42))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(42, 42, driver=drv, clock=clock, sleep=sleep)
        self.assertTrue(mv.ok)
        self.assertEqual(drv.moves, [(42, 42)])
        self.assertEqual(sleeps, [])
        self.assertEqual(mv.steps, 1)
        self.assertEqual(mv.duration, 0.0)

    def test_yields_when_the_user_moves_the_mouse(self) -> None:
        drv = FakeDriver((0, 0), deviate_after=3, deviate_to=(800, 600))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(400, 0, steps=10, duration=0.2, driver=drv,
                          clock=clock, sleep=sleep)
        self.assertFalse(mv.ok)
        self.assertTrue(mv.cancelled)
        self.assertTrue(mv.user_moved)
        self.assertFalse(mv.failsafe)
        self.assertEqual(mv.end, (800, 600))
        self.assertEqual(mv.planned, (400, 0))
        self.assertEqual(mv.steps, 3)
        self.assertEqual(len(drv.moves), 3)
        self.assertNotEqual(drv.moves[-1], (400, 0))
        self.assertIn("user moved", mv.error)
        # nine sleeps for ten steps; this stopped after the third step
        self.assertEqual(len(sleeps), 3)

    def test_interruptible_false_ignores_deviation(self) -> None:
        drv = FakeDriver((0, 0), deviate_after=2, deviate_to=(800, 600))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(200, 0, steps=5, duration=0.1, driver=drv,
                          clock=clock, sleep=sleep, interruptible=False)
        self.assertTrue(mv.ok)
        self.assertEqual(len(drv.moves), 5)
        self.assertEqual(drv.moves[-1], (200, 0))

    def test_driver_error_is_reported_not_raised(self) -> None:
        drv = FakeDriver((0, 0), fail_at=2)
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(200, 0, steps=6, duration=0.1, driver=drv,
                          clock=clock, sleep=sleep)
        self.assertFalse(mv.ok)
        self.assertFalse(mv.cancelled)
        self.assertFalse(mv.failsafe)
        self.assertEqual(mv.steps, 2)
        self.assertIn("driver broke", mv.error)

    def test_failsafe_is_flagged(self) -> None:
        drv = FakeDriver((0, 0), failsafe_at=1)
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(200, 0, steps=6, duration=0.1, driver=drv,
                          clock=clock, sleep=sleep)
        self.assertFalse(mv.ok)
        self.assertTrue(mv.failsafe)
        self.assertEqual(mv.steps, 1)

    def test_position_failure_is_reported(self) -> None:
        drv = FakeDriver(position_fails=True)
        mv = cursor.glide(200, 0, driver=drv)
        self.assertFalse(mv.ok)
        self.assertIn("no pointer", mv.error)
        self.assertEqual(mv.planned, (200, 0))

    def test_bad_target_is_reported(self) -> None:
        drv = FakeDriver((0, 0))
        mv = cursor.glide("over there", 0, driver=drv)
        self.assertFalse(mv.ok)
        self.assertIn("bad target", mv.error)

    def test_negative_duration_is_zero_and_negative_sleeps_are_skipped(self) -> None:
        drv = FakeDriver((0, 0))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(100, 0, steps=4, duration=-1, driver=drv,
                          clock=clock, sleep=sleep)
        self.assertTrue(mv.ok)
        self.assertEqual(sleeps, [])
        self.assertEqual(mv.duration, 0.0)

    def test_bad_duration_falls_back_to_distance_based(self) -> None:
        drv = FakeDriver((0, 0))
        clock, sleep, sleeps = self._clock()
        mv = cursor.glide(800, 0, steps=4, duration="slow", driver=drv,
                          clock=clock, sleep=sleep)
        self.assertTrue(mv.ok)
        self.assertGreater(sum(sleeps), 0.2)

    def test_user_position_helper(self) -> None:
        self.assertEqual(cursor.user_position(FakeDriver((7, 9))), (7, 9))
        self.assertIsNone(cursor.user_position(FakeDriver(position_fails=True)))


class ScreenActCursorTests(unittest.TestCase):
    """core.screenact travels with core.cursor.glide and refuses on takeover."""

    def setUp(self) -> None:
        from core import screenact
        self.sa = screenact
        self._orig = (screenact.available, screenact._resolve,
                      screenact._lands_on_self, screenact.pyautogui,
                      cursor.glide)
        screenact.available = lambda: (True, "")
        pt = lambda t, a, **k: (t, None)
        screenact._resolve = pt
        self.lands: list[tuple] = []
        screenact._lands_on_self = lambda x, y: (self.lands.append((x, y)) or False)
        self.gui = mock.Mock()
        screenact.pyautogui = self.gui

    def tearDown(self) -> None:
        (self.sa.available, self.sa._resolve, self.sa._lands_on_self,
         self.sa.pyautogui, cursor.glide) = self._orig

    def _glide_returns(self, mv):
        cursor.glide = lambda *a, **k: mv

    def test_click_glides_then_clicks_at_the_current_pointer(self) -> None:
        self._glide_returns(cursor.Move(True, (0, 0), (150, 115), (150, 115)))
        act = self.sa.click(Point(150, 115, origin="element", label="Save"))
        self.assertTrue(act.ok)
        self.assertEqual(act.action, "click")
        self.assertEqual(act.point, (150, 115))
        self.gui.click.assert_called_once_with(button="left", clicks=1,
                                               interval=0.0)
        self.assertEqual(self.lands, [(150, 115)])

    def test_user_taking_over_the_mouse_cancels_the_click(self) -> None:
        mv = cursor.Move(False, (0, 0), (300, 300), (150, 115), steps=4,
                         cancelled=True, user_moved=True, error="moved")
        self._glide_returns(mv)
        act = self.sa.click(Point(150, 115, origin="element", label="Save"))
        self.assertFalse(act.ok)
        self.assertIn("user moved the mouse", act.error)
        self.assertEqual(act.target, "Save")
        self.gui.click.assert_not_called()
        self.assertEqual(self.lands, [])

    def test_failsafe_during_glide_is_reported(self) -> None:
        mv = cursor.Move(False, (0, 0), (0, 0), (150, 115), failsafe=True,
                         error="corner")
        self._glide_returns(mv)
        act = self.sa.click(Point(150, 115, origin="vision"))
        self.assertFalse(act.ok)
        self.assertIn("failsafe", act.error)
        self.gui.click.assert_not_called()

    def test_glide_error_is_reported(self) -> None:
        mv = cursor.Move(False, (0, 0), (0, 0), (150, 115), error="driver broke")
        self._glide_returns(mv)
        act = self.sa.hover(Point(150, 115, origin="vision"))
        self.assertFalse(act.ok)
        self.assertIn("could not be moved: driver broke", act.error)

    def test_hover_succeeds_after_a_glide(self) -> None:
        self._glide_returns(cursor.Move(True, (0, 0), (150, 115), (150, 115)))
        act = self.sa.hover(Point(150, 115, origin="element", label="Menu"))
        self.assertTrue(act.ok)
        self.assertEqual(act.action, "hover")
        self.gui.click.assert_not_called()

    def test_drag_cancels_before_pressing_if_user_takes_over(self) -> None:
        mv = cursor.Move(False, (0, 0), (9, 9), (50, 60), cancelled=True,
                         user_moved=True, error="moved")
        self._glide_returns(mv)
        act = self.sa.drag(Point(50, 60, origin="element", label="Start"),
                           Point(90, 100, origin="element", label="End"))
        self.assertFalse(act.ok)
        self.assertIn("user moved the mouse", act.error)
        self.gui.dragTo.assert_not_called()

    def test_drag_moves_then_drags(self) -> None:
        self._glide_returns(cursor.Move(True, (0, 0), (50, 60), (50, 60)))
        act = self.sa.drag(Point(50, 60, origin="element", label="Start"),
                           Point(90, 100, origin="element", label="End"),
                           duration=0.2)
        self.assertTrue(act.ok)
        self.gui.dragTo.assert_called_once_with(90, 100, duration=0.2,
                                                button="left")
        # destination checked up front, start point re-checked on arrival
        self.assertEqual(self.lands, [(90, 100), (50, 60)])

    def test_scroll_with_target_cancels_when_user_takes_over(self) -> None:
        mv = cursor.Move(False, (0, 0), (9, 9), (50, 60), cancelled=True,
                         user_moved=True, error="moved")
        self._glide_returns(mv)
        act = self.sa.scroll("down", 2, target=Point(50, 60, origin="vision"))
        self.assertFalse(act.ok)
        self.assertIn("user moved the mouse", act.error)
        self.gui.scroll.assert_not_called()


class ComputerControlCursorTests(unittest.TestCase):
    """actions/computer_control.py uses the same glide and shows intent."""

    def setUp(self) -> None:
        from actions import computer_control as cc
        self.cc = cc
        self._orig_gui = cc.pyautogui
        self._orig_glide = cursor.glide
        self.events: list[tuple] = []
        test = self

        class Gui:
            def click(self, **kw):
                test.events.append(("click", kw))

            def dragTo(self, x, y, **kw):
                test.events.append(("dragTo", x, y, kw))

        self.gui = Gui()
        cc.pyautogui = self.gui

    def tearDown(self) -> None:
        self.cc.pyautogui = self._orig_gui
        cursor.glide = self._orig_glide

    def _glide(self, result):
        calls = []

        def fake(x, y, *, duration=None):
            calls.append((x, y, duration))
            return result
        cursor.glide = fake
        return calls

    def _player(self, fail=False):
        test = self

        class Player:
            def cursor_target(self, x, y, caption=""):
                if fail:
                    raise RuntimeError("no hud")
                test.events.append(("intent", x, y, caption))
        return Player()

    def test_click_glides_then_clicks_without_a_second_jump(self) -> None:
        calls = self._glide(cursor.Move(True, (0, 0), (10, 20), (10, 20)))
        out = self.cc.computer_control(
            {"action": "click", "x": 10, "y": 20}, player=self._player())
        self.assertEqual(out, "Clicked (10, 20) [left]")
        self.assertEqual(calls, [(10, 20, None)])
        self.assertEqual(self.events, [
            ("intent", 10, 20, "click"),
            ("click", {"button": "left", "clicks": 1}),
        ])

    def test_click_is_not_performed_when_the_user_takes_over(self) -> None:
        self._glide(cursor.Move(False, (0, 0), (300, 300), (10, 20),
                                cancelled=True, user_moved=True, error="moved"))
        out = self.cc.computer_control({"action": "click", "x": 10, "y": 20})
        self.assertIn("Click not performed", out)
        self.assertIn("you moved the mouse", out)
        self.assertFalse(any(e[0] == "click" for e in self.events))

    def test_move_reports_glide_failures_and_failsafe(self) -> None:
        self._glide(cursor.Move(False, (0, 0), (0, 0), (5, 6),
                                failsafe=True, error="corner"))
        out = self.cc._move(5, 6)
        self.assertIn("Mouse not moved", out)
        self.assertIn("failsafe", out)
        self._glide(cursor.Move(False, (0, 0), (0, 0), (5, 6), error="boom"))
        out = self.cc._move(5, 6)
        self.assertIn("could not be moved: boom", out)

    def test_drag_glides_to_the_start_then_drags(self) -> None:
        calls = self._glide(cursor.Move(True, (0, 0), (5, 6), (5, 6)))
        out = self.cc._drag(5, 6, 70, 80)
        self.assertEqual(out, "Dragged (5,6) → (70,80)")
        self.assertEqual(calls, [(5, 6, None)])
        self.assertEqual(self.events, [("dragTo", 70, 80,
                                        {"duration": 0.5, "button": "left"})])

    def test_drag_is_not_performed_when_the_user_takes_over(self) -> None:
        self._glide(cursor.Move(False, (0, 0), (9, 9), (5, 6),
                                cancelled=True, user_moved=True, error="moved"))
        out = self.cc._drag(5, 6, 70, 80)
        self.assertIn("Drag not performed", out)
        self.assertEqual(self.events, [])

    def test_move_and_drag_show_intent_at_the_destination(self) -> None:
        self._glide(cursor.Move(True, (0, 0), (5, 6), (5, 6)))
        self.cc.computer_control({"action": "move", "x": 5, "y": 6},
                                 player=self._player())
        self._glide(cursor.Move(True, (0, 0), (5, 6), (5, 6)))
        self.cc.computer_control({"action": "drag", "x1": 1, "y1": 2,
                                  "x2": 70, "y2": 80},
                                 player=self._player())
        intents = [e for e in self.events if e[0] == "intent"]
        self.assertEqual(intents, [("intent", 5, 6, "move"),
                                   ("intent", 70, 80, "drag")])

    def test_a_broken_player_or_missing_method_never_blocks(self) -> None:
        self._glide(cursor.Move(True, (0, 0), (10, 20), (10, 20)))
        out = self.cc.computer_control(
            {"action": "click", "x": 10, "y": 20}, player=self._player(fail=True))
        self.assertEqual(out, "Clicked (10, 20) [left]")
        out = self.cc.computer_control({"action": "click", "x": 10, "y": 20},
                                       player=object())
        self.assertEqual(out, "Clicked (10, 20) [left]")

    def test_clicks_without_coordinates_do_not_glide(self) -> None:
        calls = self._glide(cursor.Move(True, (0, 0), (0, 0), (0, 0)))
        out = self.cc.computer_control({"action": "click"})
        self.assertEqual(out, "Clicked at current position [left]")
        self.assertEqual(calls, [])


if __name__ == "__main__":
    unittest.main()
