"""core/presence.py — being there, and what happened while you were not.

Pure state machine and digest builder: a made-up clock and made-up audit
entries, no desktop and no Qt.
"""
from __future__ import annotations

import unittest
from unittest import mock

from core import presence


class LevelTests(unittest.TestCase):
    def test_thresholds(self) -> None:
        self.assertEqual(presence.level_for(0), presence.PRESENT)
        self.assertEqual(presence.level_for(89.9), presence.PRESENT)
        self.assertEqual(presence.level_for(90), presence.AMBIENT)
        self.assertEqual(presence.level_for(299), presence.AMBIENT)
        self.assertEqual(presence.level_for(300), presence.AWAY)
        self.assertEqual(presence.level_for(3600), presence.AWAY)

    def test_busy_keeps_the_display_present(self) -> None:
        self.assertEqual(presence.level_for(900, busy=True), presence.PRESENT)
        self.assertEqual(presence.level_for(120, busy=True), presence.PRESENT)

    def test_no_foreground_only_counts_when_quiet(self) -> None:
        self.assertEqual(presence.level_for(10, foreground=False),
                         presence.PRESENT)
        self.assertEqual(presence.level_for(100, foreground=False),
                         presence.AWAY)

    def test_bad_idle_values_are_present(self) -> None:
        for value in (None, "soon", "", object(), -50):
            self.assertEqual(presence.level_for(value), presence.PRESENT)

    def test_duration_phrases(self) -> None:
        self.assertEqual(presence.duration(0), "less than a minute")
        self.assertEqual(presence.duration(59), "less than a minute")
        self.assertEqual(presence.duration(60), "1 minute")
        self.assertEqual(presence.duration(120), "2 minutes")
        self.assertEqual(presence.duration(3600), "1 hour")
        self.assertEqual(presence.duration(3660), "1 hour 1 minute")
        self.assertEqual(presence.duration(7500), "2 hours 5 minutes")
        self.assertEqual(presence.duration("nope"), "less than a minute")


class StateMachineTests(unittest.TestCase):
    def _run(self, p, *steps):
        """steps: (idle, kwargs, now) -> list of events."""
        out = []
        for idle, kw, now in steps:
            out.append(p.update(idle, now=now, **kw))
        return out

    def test_quiet_progression_ambient_away_back(self) -> None:
        p = presence.Presence()
        ev = self._run(
            p,
            (0, {}, 1000),                    # still present
            (100, {}, 1090),                  # 90 s quiet -> ambient
            (150, {}, 1140),                  # still ambient: no event
            (310, {}, 1300),                  # past 5 min -> away
            (330, {}, 1320),                  # still away: no event
            (2, {}, 1330),                    # input at 1330 -> back
        )
        self.assertEqual(ev, [None, "ambient", None, "away", None, "back"])
        self.assertEqual(p.level, presence.PRESENT)
        # Last input was at 1000 - 0 = 1000? No: the ambient sample was at
        # 1090 with 100 s idle, so the user went quiet at 990.
        self.assertEqual(p.last_digest_since, 990.0)
        self.assertEqual(p.last_away_seconds, 340.0)
        self.assertEqual(p.last_return_at, 1330.0)

    def test_brief_quiet_is_not_an_away_return(self) -> None:
        p = presence.Presence()
        ev = self._run(p, (0, {}, 100), (100, {}, 200), (3, {}, 210))
        self.assertEqual(ev, [None, "ambient", "present"])
        self.assertEqual(p.last_away_seconds, 0.0)
        self.assertEqual(p.last_digest_since, 0.0)

    def test_busy_brightens_but_does_not_erase_being_away(self) -> None:
        p = presence.Presence()
        # User goes away at 1000 (idle starts), assistant answers a queued
        # task aloud while nobody is there.
        self._run(p, (0, {}, 1000), (100, {}, 1090), (310, {}, 1300))
        ev = p.update(320, busy=True, now=1310)
        self.assertEqual(ev, "present")
        self.assertEqual(p.level, presence.PRESENT)     # HUD stays bright
        self.assertEqual(p.state, presence.AWAY)        # user still away
        # Speech ends; still no input.
        ev = p.update(330, busy=False, now=1320)
        self.assertEqual(ev, "away")
        self.assertEqual(p.level, presence.AWAY)
        # The user comes back while the assistant happens to be speaking:
        # the real return is still reported even though the HUD never dimmed.
        ev = p.update(0, busy=True, now=1400)
        self.assertEqual(ev, "back")
        self.assertEqual(p.level, presence.PRESENT)     # already bright
        self.assertEqual(p.last_digest_since, 990.0)
        self.assertEqual(p.last_away_seconds, 410.0)

    def test_return_and_busy_in_the_same_observation(self) -> None:
        p = presence.Presence()
        self._run(p, (0, {}, 100), (100, {}, 200), (400, {}, 500))
        self.assertEqual(p.state, presence.AWAY)
        ev = p.update(0, busy=True, now=510)            # return + busy at once
        self.assertEqual(ev, "back")
        self.assertEqual(p.level, presence.PRESENT)
        self.assertEqual(p.last_digest_since, 100.0)

    def test_busy_delays_the_dim_until_it_ends(self) -> None:
        p = presence.Presence()
        self._run(p, (0, {}, 100), (100, {"busy": True}, 200))
        self.assertEqual(p.state, presence.AMBIENT)
        self.assertEqual(p.level, presence.PRESENT)      # still speaking/listening
        ev = p.update(130, busy=False, now=230)
        self.assertEqual(ev, "ambient")
        self.assertEqual(p.level, presence.AMBIENT)
        self.assertEqual(p.since, 230)

    def test_locked_screen_with_no_foreground_goes_away(self) -> None:
        p = presence.Presence()
        self._run(p, (0, {}, 100))
        ev = p.update(120, foreground=False, now=220)
        self.assertEqual(ev, "away")
        self.assertEqual(p.level, presence.AWAY)

    def test_constructor_clock_is_used_when_now_is_omitted(self) -> None:
        p = presence.Presence(clock=lambda: 500.0)
        self.assertEqual(p.since, 500.0)
        self.assertIsNone(p.update(1))
        self.assertEqual(p.update(400), "away")
        self.assertEqual(p.since, 500.0)
        self.assertEqual(p.update(1), "back")

    def test_custom_thresholds(self) -> None:
        p = presence.Presence(ambient_after=5, away_after=10)
        self.assertEqual(p.update(6, now=100), "ambient")
        self.assertEqual(p.update(11, now=105), "away")
        self.assertEqual(p.update(0, now=110), "back")


def _entry(kind, name, ts, *, status="ok", detail="", event=None, time_s="14:02"):
    e = {"ts": ts, "time": time_s, "kind": kind, "name": name,
         "detail": detail, "status": status}
    if event is not None:
        e["extra"] = {"event": event}
    return e


class DigestTests(unittest.TestCase):
    def test_only_entries_after_since_and_before_now_count(self) -> None:
        entries = [
            _entry("watch", "before", 90, event="fired"),
            _entry("watch", "exactly since", 100),
            _entry("watch", "in window", 150),
            _entry("watch", "after now", 500),
        ]
        d = presence.digest(100, now=400, entries=entries)
        self.assertEqual([i["name"] for i in d["items"]], ["in window"])
        self.assertEqual(d["count"], 1)

    def test_quiet_away_period_has_empty_digest(self) -> None:
        d = presence.digest(100, now=400, entries=[])
        self.assertEqual(d["count"], 0)
        self.assertEqual(d["items"], [])
        self.assertEqual(d["headline"], "")
        self.assertEqual(d["message"], "")
        self.assertEqual(d["text"], "")
        self.assertEqual(d["seconds"], 300.0)

    def test_tasks_watches_and_routines_are_summarised(self) -> None:
        entries = [
            _entry("watch", "build.log changed", 130, time_s="14:05"),
            _entry("task", "Read the paper", 140, event="done"),
            _entry("task", "Deploy plugin", 150, status="error",
                   detail="permission denied", event="failed"),
            _entry("routine", "Morning brief", 160),
            _entry("routine", "Night backup", 170, status="error",
                   detail="disk full"),
            _entry("tool", "watch_for", 180, status="error"),
        ]
        d = presence.digest(100, now=400, entries=entries)
        self.assertEqual(d["count"], 5)
        texts = [i["text"] for i in d["items"]]
        self.assertEqual(texts, [
            "Watch fired — build.log changed",
            "Task finished — Read the paper",
            "Task failed — Deploy plugin: permission denied",
            "Routine ran — Morning brief",
            "Routine failed — Night backup: disk full",
        ])
        self.assertEqual(
            d["headline"],
            "1 task finished, 1 task failed, 1 watch fired, "
            "1 routine ran and 1 routine failed")
        self.assertEqual(
            d["message"],
            "You were away for 5 minutes. 1 task finished, 1 task failed, "
            "1 watch fired, 1 routine ran and 1 routine failed.")
        self.assertIn("While you were away for 5 minutes:", d["text"])
        self.assertIn("14:05  Watch fired — build.log changed", d["text"])

    def test_task_started_is_dropped_when_it_also_finished(self) -> None:
        entries = [
            _entry("task", "Deep research", 110, event="started"),
            _entry("task", "Deep research", 140, event="done"),
            _entry("task", "Still running", 150, event="started"),
        ]
        d = presence.digest(100, now=400, entries=entries)
        texts = [i["text"] for i in d["items"]]
        self.assertEqual(texts, [
            "Task finished — Deep research",
            "Task started — Still running",
        ])
        self.assertIn("1 task started", d["headline"])

    def test_cancelled_task_and_pluralisation(self) -> None:
        entries = [
            _entry("task", "Old job", 110, event="cancelled"),
            _entry("watch", "a", 120),
            _entry("watch", "b", 130),
        ]
        d = presence.digest(100, now=100 + 3600, entries=entries)
        self.assertEqual(d["headline"], "1 task cancelled and 2 watches fired")
        self.assertTrue(d["message"].startswith("You were away for 1 hour."))
        self.assertIn("Task cancelled — Old job", d["text"])

    def test_irrelevant_and_malformed_entries_are_skipped(self) -> None:
        entries = [
            None, "nope", 42, {},
            {"kind": "tool", "name": "x", "ts": 150},
            {"kind": "task", "name": "no event", "ts": 150},
            {"kind": "watch", "name": "bad ts", "ts": "soon"},
            {"kind": "routine", "name": "run", "ts": 160, "status": "ok"},
        ]
        d = presence.digest(100, now=400, entries=entries)
        self.assertEqual(d["count"], 1)
        self.assertEqual(d["items"][0]["text"], "Routine ran — run")

    def test_long_digests_keep_the_newest_items(self) -> None:
        entries = [_entry("watch", f"watch {i}", 100 + i) for i in range(20)]
        d = presence.digest(100, now=400, entries=entries)
        self.assertEqual(d["count"], presence.MAX_DIGEST_ITEMS)
        self.assertEqual(d["items"][0]["name"], "watch 8")
        self.assertEqual(d["items"][-1]["name"], "watch 19")
        self.assertEqual(d["headline"], "12 watches fired")

    def test_bad_since_is_treated_as_zero(self) -> None:
        entries = [_entry("watch", "w", 5)]
        d = presence.digest("not-a-time", now=100, entries=entries)
        self.assertEqual(d["count"], 1)

    def test_default_source_is_the_audit_ring(self) -> None:
        entries = [_entry("watch", "from audit", 200)]
        with mock.patch.object(presence.audit, "recent", return_value=entries):
            d = presence.digest(100, now=400)
        self.assertEqual(d["count"], 1)
        self.assertEqual(d["items"][0]["name"], "from audit")

    def test_audit_failure_yields_an_empty_digest(self) -> None:
        with mock.patch.object(presence.audit, "recent",
                               side_effect=RuntimeError("boom")):
            d = presence.digest(100, now=400)
        self.assertEqual(d["count"], 0)
        self.assertEqual(d["text"], "")

    def test_detail_is_bounded_and_newlines_are_flattened(self) -> None:
        entries = [_entry("task", "Job", 150, status="error",
                          detail="line one\nline two " + "x" * 400,
                          event="failed")]
        d = presence.digest(100, now=400, entries=entries)
        item = d["items"][0]
        self.assertNotIn("\n", item["text"])
        self.assertLessEqual(len(item["text"]), 220)
        self.assertIn("line one line two", item["text"])


if __name__ == "__main__":
    unittest.main()
