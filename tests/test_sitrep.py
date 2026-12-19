"""core/sitrep.py and actions/sitrep.py — the situation-report data source.

The heavy collectors are replaced with fixed dictionaries here, so the tests
are about orchestration, fallback behaviour and wording; one smoke test runs
the real collectors and only checks that every section keeps its shape.
"""
from __future__ import annotations

import unittest
from unittest import mock

from core import sitrep
from actions import sitrep as action


def _fixed_collectors():
    return {
        "_collect_identity": {
            "engine": "GEMINI LIVE", "voice": "CHARON", "assistant_name": "JARVIS",
            "user_name": "Tony", "mode": "gemini", "brief": True,
        },
        "_collect_now": {
            "available": True, "foreground": True, "app": "Visual Studio Code",
            "app_raw": "Code.exe", "title": "core/sitrep.py — Mark-LVII-main",
            "idle": False, "idle_seconds": 0.0, "active_for": 720.0,
            "in_app_for": 720.0, "summary": "CODE · 12m",
            "text": ("You are in Visual Studio Code — core/sitrep.py, and have "
                     "been for 12 minutes (12 minutes in this app)."),
        },
        "_collect_system": {
            "cpu": 12.4, "mem": 47.6, "boot": 0.0, "uptime_seconds": 14700.0,
            "uptime": "4h 05m", "processes": 214,
        },
        "_collect_watches": {
            "total": 3, "active": 2, "fired": 1,
            "items": [{"id": "w1", "kind": "file", "summary": "Downloads",
                       "message": "new file", "enabled": True, "fired_count": 0,
                       "last_fired": 0.0}],
        },
        "_collect_tasks": {
            "total": 2, "active": 1,
            "counts": {"queued": 0, "scheduled": 0, "running": 1,
                       "waiting_quota": 0, "done": 1, "failed": 0, "cancelled": 0},
            "items": [{"id": "t1", "title": "Compare SSDs", "status": "running",
                       "agent": "general", "used_seconds": 30.0, "rounds": 1,
                       "budget_minutes": 10, "error": "", "result": "",
                       "deliver": "voice"}],
        },
        "_collect_routines": {
            "total": 4, "enabled": 3,
            "items": [{"id": "r1", "name": "Opening briefing", "kind": "builtin",
                       "trigger": "startup", "schedule": "when the assistant starts",
                       "enabled": True, "quiet": False, "next_ts": 0.0,
                       "next_label": "", "runs": 2, "builtin": "briefing"}],
        },
        "_collect_activity": [
            {"time": "19:41:02", "ts": 1.0, "kind": "tool", "name": "current_context",
             "status": "ok", "detail": "You are in Visual Studio Code", "duration_ms": 12},
        ],
        "_collect_memory": {
            "facts": 14,
            "latest": [{"category": "identity", "key": "name", "value": "Tony",
                        "updated": "2026-12-15"}],
        },
        "_collect_episodes": {"turns": 230, "oldest": 1.0, "newest": 2.0},
    }


def _patched_gather(overrides=None):
    """Start patchers for every collector plus optional overrides/failures."""
    values = _fixed_collectors()
    values.update(overrides or {})
    patches = []
    for name, value in values.items():
        if isinstance(value, Exception):
            patches.append(mock.patch.object(sitrep, name, side_effect=value))
        elif name == "_collect_activity":
            patches.append(mock.patch.object(sitrep, name, return_value=value))
        else:
            patches.append(mock.patch.object(sitrep, name, return_value=value))
    return patches


class _PatchedCase(unittest.TestCase):
    def _start(self, overrides=None):
        for p in _patched_gather(overrides):
            p.start()
            self.addCleanup(p.stop)


class HelperTests(unittest.TestCase):
    def test_greeting_boundaries(self) -> None:
        self.assertEqual(sitrep.greeting(5), "Good morning")
        self.assertEqual(sitrep.greeting(11), "Good morning")
        self.assertEqual(sitrep.greeting(12), "Good afternoon")
        self.assertEqual(sitrep.greeting(17), "Good afternoon")
        self.assertEqual(sitrep.greeting(18), "Good evening")
        self.assertEqual(sitrep.greeting(23), "Good evening")
        self.assertEqual(sitrep.greeting(0), "Good evening")
        self.assertEqual(sitrep.greeting(4), "Good evening")

    def test_greeting_never_raises_on_junk(self) -> None:
        self.assertIn(sitrep.greeting("not-an-hour"),  # type: ignore[arg-type]
                      ("Good morning", "Good afternoon", "Good evening"))

    def test_format_uptime(self) -> None:
        self.assertEqual(sitrep.format_uptime(None), "--")
        self.assertEqual(sitrep.format_uptime("bogus"), "--")
        self.assertEqual(sitrep.format_uptime(-50), "<1m")
        self.assertEqual(sitrep.format_uptime(30), "<1m")
        self.assertEqual(sitrep.format_uptime(60), "1m")
        self.assertEqual(sitrep.format_uptime(59 * 60), "59m")
        self.assertEqual(sitrep.format_uptime(3660), "1h 01m")
        self.assertEqual(sitrep.format_uptime(25 * 3600), "1d 01h")


class GatherTests(_PatchedCase):
    def test_gather_returns_every_section(self) -> None:
        self._start()
        ts = 1_765_824_000.0
        d = sitrep.gather(now=ts)

        for key in ("generated", "clock", "clock_seconds", "date", "date_long",
                    "day", "greeting", "assistant_name", "user_name", "identity",
                    "now", "system", "watches", "tasks", "routines", "activity",
                    "memory", "episodes", "errors"):
            self.assertIn(key, d)
        self.assertEqual(d["generated"], ts)
        self.assertEqual(d["assistant_name"], "JARVIS")
        self.assertEqual(d["user_name"], "Tony")
        self.assertEqual(d["now"]["app"], "Visual Studio Code")
        self.assertEqual(d["watches"]["active"], 2)
        self.assertEqual(d["tasks"]["active"], 1)
        self.assertEqual(d["routines"]["enabled"], 3)
        self.assertEqual(d["memory"]["facts"], 14)
        self.assertEqual(d["episodes"]["turns"], 230)
        self.assertEqual(len(d["activity"]), 1)
        self.assertEqual(d["errors"], {})
        from datetime import datetime
        dt = datetime.fromtimestamp(ts)
        self.assertEqual(d["clock"], dt.strftime("%H:%M"))
        self.assertEqual(d["greeting"], sitrep.greeting(dt.hour))

    def test_one_broken_section_keeps_its_empty_shape(self) -> None:
        self._start({"_collect_watches": RuntimeError("watch store on fire")})
        d = sitrep.gather(now=1_765_824_000.0)

        self.assertEqual(d["watches"], sitrep._empty_watches())
        self.assertIn("watch store on fire", d["errors"]["watches"])
        self.assertEqual(d["tasks"]["active"], 1)       # other sections intact
        self.assertEqual(d["now"]["app"], "Visual Studio Code")

    def test_every_section_can_fail_without_raising(self) -> None:
        overrides = {name: RuntimeError("boom")
                     for name in _fixed_collectors()}
        self._start(overrides)
        d = sitrep.gather(now=1_765_824_000.0)

        self.assertEqual(d["identity"], sitrep._empty_identity())
        self.assertEqual(d["now"], sitrep._empty_now())
        self.assertEqual(d["system"], sitrep._empty_system())
        self.assertEqual(d["watches"], sitrep._empty_watches())
        self.assertEqual(d["tasks"], sitrep._empty_tasks())
        self.assertEqual(d["routines"], sitrep._empty_routines())
        self.assertEqual(d["activity"], [])
        self.assertEqual(d["memory"], sitrep._empty_memory())
        self.assertEqual(d["episodes"], sitrep._empty_episodes())
        self.assertEqual(set(d["errors"]), set(name[len("_collect_"):]
                                               for name in _fixed_collectors()))

    def test_real_collectors_keep_their_shape(self) -> None:
        d = sitrep.gather()
        self.assertIsInstance(d["identity"], dict)
        self.assertIsInstance(d["now"], dict)
        self.assertIsInstance(d["system"], dict)
        self.assertIsInstance(d["watches"]["items"], list)
        self.assertIsInstance(d["tasks"]["items"], list)
        self.assertIsInstance(d["routines"]["items"], list)
        self.assertIsInstance(d["activity"], list)
        self.assertIsInstance(d["memory"]["latest"], list)
        self.assertIsInstance(d["episodes"]["turns"], int)
        self.assertIsInstance(d["errors"], dict)


class SummaryTests(_PatchedCase):
    def test_summary_speaks_the_fixed_situation(self) -> None:
        self._start()
        text = sitrep.summary()
        self.assertIn("Tony.", text)
        self.assertIn("It is ", text)
        self.assertIn("You are in Visual Studio Code", text)
        self.assertIn("1 background task active, 2 watches armed, and 3 routines enabled.", text)
        self.assertIn("Systems nominal: CPU 12%, memory 48%, uptime 4h 05m.", text)
        self.assertIn("I hold 14 remembered facts and 230 recorded conversation turns.", text)
        self.assertIn("The last recorded action was tool current_context (ok).", text)

    def test_summary_uses_supplied_data_and_datetime_words(self) -> None:
        data = {
            "greeting": "Good evening", "user_name": "Tony", "clock": "19:42",
            "date_long": "Tuesday 15 December 2026",
            "now": {"text": "You are in Notes.", "available": True},
            "tasks": {"active": 1}, "watches": {"active": 2},
            "routines": {"enabled": 3},
            "system": {"cpu": 91.0, "mem": 40.0, "uptime": "2h 00m"},
            "memory": {"facts": 2}, "episodes": {"turns": 1},
            "activity": [{"kind": "watch", "name": "Downloads", "status": "error"}],
        }
        text = sitrep.summary(data)
        self.assertTrue(text.startswith("Good evening, Tony. It is 19:42 on Tuesday 15 December 2026."))
        self.assertIn("1 background task active, 2 watches armed, and 3 routines enabled.", text)
        self.assertIn("System under load: CPU 91%, memory 40%, uptime 2h 00m.", text)
        self.assertIn("2 remembered facts and 1 recorded conversation turn.", text)
        self.assertIn("The last recorded action was watch Downloads (error).", text)

    def test_summary_is_honest_when_sections_are_empty(self) -> None:
        text = sitrep.summary({})
        self.assertIn("0 background tasks active, 0 watches armed, and 0 routines enabled.", text)
        self.assertIn("System telemetry is unavailable.", text)
        self.assertIn("I have not stored any facts or conversation turns yet.", text)
        self.assertNotIn("last recorded action", text)

    def test_summary_explains_its_own_failure(self) -> None:
        with mock.patch.object(sitrep, "gather", side_effect=RuntimeError("nope")):
            # summary() catches its own errors, including a failed gather.
            text = sitrep.summary(None)
        self.assertIn("could not assemble a situation report", text)

    def test_summary_mentions_graph_counts_when_present(self) -> None:
        data = {
            "greeting": "Good morning", "user_name": "Tony", "clock": "08:00",
            "date_long": "Wednesday 17 December 2026",
            "now": {"available": False},
            "tasks": {"active": 0}, "watches": {"active": 0},
            "routines": {"enabled": 0}, "system": {},
            "memory": {"facts": 2, "graph": {"current": 3, "entities": 4}},
            "episodes": {"turns": 5},
        }
        text = sitrep.summary(data)
        self.assertIn("2 remembered facts and 5 recorded conversation turns.", text)
        self.assertIn("The knowledge graph holds 3 current facts across 4 entities.", text)

        data["memory"] = {"facts": 1, "graph": {"current": 1, "entities": 1}}
        singular = sitrep.summary(data)
        self.assertIn("The knowledge graph holds 1 current fact across 1 entity.", singular)

        data["memory"] = {"facts": 2, "graph": {"current": 0, "entities": 4}}
        self.assertNotIn("knowledge graph", sitrep.summary(data))

    def test_collect_memory_attaches_graph_counts(self) -> None:
        with mock.patch("memory.memory_manager.all_entries_for_ui", return_value=[]), \
                mock.patch("memory.graph.stats", return_value={
                    "current": 2, "entities": 3, "facts": 5,
                    "last_consolidated": 123.0}):
            out = sitrep._collect_memory()
        self.assertEqual(out["graph"], {"current": 2, "entities": 3,
                                        "total": 5, "last_consolidated": 123.0})

    def test_collect_memory_survives_a_broken_graph(self) -> None:
        rows = [{"category": "identity", "key": "name", "value": "Tony",
                 "updated": "2026-12-15"}]
        with mock.patch("memory.memory_manager.all_entries_for_ui", return_value=rows), \
                mock.patch("memory.graph.stats", side_effect=RuntimeError("locked")):
            out = sitrep._collect_memory()
        self.assertEqual(out["facts"], 1)
        self.assertEqual(out["latest"][0]["value"], "Tony")
        self.assertEqual(out["graph"], {"current": 0, "entities": 0,
                                        "total": 0, "last_consolidated": 0.0})

    def test_summary_falls_back_when_data_is_unusable(self) -> None:
        text = sitrep.summary(None)  # real gather, always safe
        self.assertIn("Background:", text)


class BootCheckTests(_PatchedCase):
    def test_boot_checks_reveal_every_subsystem(self) -> None:
        self._start()
        checks = sitrep.boot_checks("JARVIS")
        labels = [c["label"] for c in checks]
        self.assertEqual(labels, [
            "NEURAL LINK", "CORE TELEMETRY", "MEMORY CORE", "WATCH ENGINE",
            "ROUTINES", "TASK QUEUE", "DESKTOP CONTEXT",
        ])
        by = {c["label"]: c for c in checks}
        self.assertEqual(by["NEURAL LINK"]["detail"], "JARVIS · GEMINI LIVE · CHARON")
        self.assertEqual(by["CORE TELEMETRY"]["detail"], "CPU 12% · MEM 48% · UP 4h 05m")
        self.assertEqual(by["MEMORY CORE"]["detail"], "14 facts · 230 turns")
        self.assertEqual(by["WATCH ENGINE"]["detail"], "2 armed · 3 stored")
        self.assertEqual(by["ROUTINES"]["detail"], "3 enabled · 4 defined")
        self.assertEqual(by["TASK QUEUE"]["detail"], "1 active")
        self.assertTrue(by["DESKTOP CONTEXT"]["ok"])
        self.assertTrue(all(c["ok"] for c in checks))

    def test_boot_checks_mark_unreadable_subsystems(self) -> None:
        data = {
            "assistant_name": "FRIDAY",
            "identity": {"engine": "LOCAL OLLAMA", "voice": "KORE",
                         "assistant_name": "FRIDAY"},
            "system": sitrep._empty_system(),
            "now": sitrep._empty_now(),
            "tasks": sitrep._empty_tasks(),
        }
        checks = sitrep.boot_checks("", data)
        by = {c["label"]: c for c in checks}
        self.assertEqual(by["NEURAL LINK"]["detail"], "FRIDAY · LOCAL OLLAMA · KORE")
        self.assertFalse(by["CORE TELEMETRY"]["ok"])
        self.assertFalse(by["DESKTOP CONTEXT"]["ok"])
        self.assertEqual(by["TASK QUEUE"]["detail"], "idle")

    def test_boot_checks_never_raises_when_gather_explodes(self) -> None:
        with mock.patch.object(sitrep, "gather", side_effect=RuntimeError("no data")):
            checks = sitrep.boot_checks("JARVIS")
        self.assertEqual(len(checks), 1)
        self.assertEqual(checks[0]["label"], "DIAGNOSTICS")
        self.assertFalse(checks[0]["ok"])


class SitrepActionTests(unittest.TestCase):
    def test_tool_metadata(self) -> None:
        self.assertEqual(action.TOOL["name"], "show_sitrep")
        self.assertIs(action.TOOL["handler"], action.show_sitrep)
        self.assertEqual(action.TOOL["parameters"]["required"], [])

    def test_action_asks_ui_for_overlay_and_returns_summary(self) -> None:
        class Player:
            def __init__(self) -> None:
                self.calls = 0

            def show_sitrep(self) -> None:
                self.calls += 1

        player = Player()
        with mock.patch.object(action._sitrep, "gather", return_value={"x": 1}), \
             mock.patch.object(action._sitrep, "summary", return_value="SITREP TEXT"):
            text = action.show_sitrep({}, player)
        self.assertEqual(text, "SITREP TEXT")
        self.assertEqual(player.calls, 1)

    def test_action_works_without_a_player(self) -> None:
        with mock.patch.object(action._sitrep, "gather", return_value={"x": 1}), \
             mock.patch.object(action._sitrep, "summary", return_value="SITREP TEXT"):
            self.assertEqual(action.show_sitrep({}), "SITREP TEXT")

    def test_ui_failure_costs_the_screen_not_the_answer(self) -> None:
        class Broken:
            def show_sitrep(self) -> None:
                raise RuntimeError("no window")

        with mock.patch.object(action._sitrep, "gather", return_value={"x": 1}), \
             mock.patch.object(action._sitrep, "summary", return_value="SITREP TEXT"):
            self.assertEqual(action.show_sitrep({}, Broken()), "SITREP TEXT")

    def test_action_never_raises_when_core_fails(self) -> None:
        with mock.patch.object(action._sitrep, "gather", side_effect=RuntimeError("broken")):
            text = action.show_sitrep({}, None)
        self.assertIn("could not assemble a situation report", text)


if __name__ == "__main__":
    unittest.main()
