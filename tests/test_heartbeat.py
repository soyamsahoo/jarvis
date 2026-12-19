"""core/heartbeat.py + actions/heartbeat.py — the quiet periodic self-check.

No network and no real model call: `ask`, `collect` and `notify` are injected
or patched, and config, audit, HEARTBEAT.md and heartbeat.json all live in a
temp directory. Covers config normalisation, HEARTBEAT.md parsing/editing,
quiet hours, state persistence, reply parsing, the state snapshot and prompt
(including untrusted calendar/inbox wrapping), run_once outcomes, the daemon
loop, and the model-facing action.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from actions import heartbeat as action
from core import audit, heartbeat as hb
from memory import config_manager


class _HeartbeatCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-hb-test-")
        self.root = Path(self._tmp.name)
        self._old = {
            "cfg_dir": config_manager.CONFIG_DIR,
            "cfg_file": config_manager.CONFIG_FILE,
            "audit": audit._AUDIT_DIR,
            "file": hb.HEARTBEAT_FILE,
            "state": hb.STATE_FILE,
        }
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        audit._AUDIT_DIR = self.root / "audit"
        hb.HEARTBEAT_FILE = self.root / "memory" / "HEARTBEAT.md"
        hb.STATE_FILE = self.root / "memory" / "heartbeat.json"
        audit.clear()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        daemon = hb.active_daemon()
        if daemon is not None:
            try:
                daemon.stop(timeout=2.0)
            except Exception:
                pass
        config_manager.CONFIG_DIR = self._old["cfg_dir"]
        config_manager.CONFIG_FILE = self._old["cfg_file"]
        audit._AUDIT_DIR = self._old["audit"]
        hb.HEARTBEAT_FILE = self._old["file"]
        hb.STATE_FILE = self._old["state"]
        audit.clear()
        self._tmp.cleanup()

    def _write_checks(self, *checks: str) -> None:
        hb.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        hb.HEARTBEAT_FILE.write_text(
            "\n".join(f"- {c}" for c in checks) + "\n", encoding="utf-8")


# ── Config ──────────────────────────────────────────────────────────────────

class HeartbeatConfigTests(_HeartbeatCase):
    def test_missing_config_returns_defaults(self) -> None:
        self.assertEqual(config_manager.get_heartbeat_config(), {
            "enabled": True,
            "interval_minutes": 30,
            "quiet_hours": "23:00-07:00",
        })

    def test_save_merges_fields_and_preserves_other_keys(self) -> None:
        config_manager.save_google_config(client_id="keep-client")
        saved = config_manager.save_heartbeat_config(
            enabled=False, interval_minutes=45, quiet_hours="22:00-6:30")
        self.assertEqual(saved, {
            "enabled": False,
            "interval_minutes": 45,
            "quiet_hours": "22:00-06:30",
        })
        # Only the named field changes; sibling heartbeat keys and other
        # settings in api_keys.json survive.
        saved = config_manager.save_heartbeat_config(interval_minutes=10)
        self.assertEqual(saved["enabled"], False)
        self.assertEqual(saved["interval_minutes"], 10)
        self.assertEqual(saved["quiet_hours"], "22:00-06:30")
        raw = json.loads(config_manager.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertEqual(raw["google_oauth_client_id"], "keep-client")

    def test_interval_is_clamped_and_bool_rejected(self) -> None:
        self.assertEqual(
            config_manager.save_heartbeat_config(interval_minutes=1)["interval_minutes"], 5)
        self.assertEqual(
            config_manager.save_heartbeat_config(interval_minutes=99999)["interval_minutes"], 1440)
        self.assertEqual(
            config_manager.save_heartbeat_config(interval_minutes="20")["interval_minutes"], 20)
        with self.assertRaises(ValueError):
            config_manager.save_heartbeat_config(interval_minutes=True)
        self.assertEqual(config_manager.get_heartbeat_config()["interval_minutes"], 20)

    def test_invalid_quiet_hours_raise_without_writing(self) -> None:
        config_manager.save_heartbeat_config(quiet_hours="23:00-07:00")
        for bad in ("25:00-07:00", "23:00", "night", "23:60-07:00", "a-b"):
            with self.assertRaises(ValueError, msg=bad):
                config_manager.save_heartbeat_config(quiet_hours=bad, enabled=False)
        conf = config_manager.get_heartbeat_config()
        self.assertEqual(conf["quiet_hours"], "23:00-07:00")
        self.assertTrue(conf["enabled"])

    def test_quiet_hours_normalisation_and_clearing(self) -> None:
        self.assertEqual(
            config_manager.save_heartbeat_config(quiet_hours="7:5-9:30")["quiet_hours"],
            "07:05-09:30")
        self.assertEqual(
            config_manager.save_heartbeat_config(quiet_hours=" 22 - 6 ")["quiet_hours"],
            "22:00-06:00")
        self.assertEqual(
            config_manager.save_heartbeat_config(quiet_hours="")["quiet_hours"], "")
        # None leaves the field alone (currently off / empty).
        self.assertEqual(
            config_manager.save_heartbeat_config(quiet_hours=None)["quiet_hours"], "")
        config_manager.save_heartbeat_config(quiet_hours="22:00-06:00")
        self.assertEqual(
            config_manager.save_heartbeat_config(quiet_hours=None)["quiet_hours"],
            "22:00-06:00")

    def test_enabled_string_values_are_understood(self) -> None:
        for raw, expected in (("off", False), ("false", False), ("no", False),
                              ("0", False), ("yes", True), (True, True), (1, True)):
            config_manager.CONFIG_FILE.write_text(
                json.dumps({"heartbeat_enabled": raw}), encoding="utf-8")
            self.assertIs(config_manager.get_heartbeat_config()["enabled"], expected, raw)

    def test_getter_falls_back_on_corrupt_stored_values(self) -> None:
        config_manager.CONFIG_FILE.write_text(json.dumps({
            "heartbeat_interval_minutes": "junk",
            "heartbeat_quiet_hours": "not-a-window",
        }), encoding="utf-8")
        conf = config_manager.get_heartbeat_config()
        self.assertEqual(conf["interval_minutes"], 30)
        self.assertEqual(conf["quiet_hours"], "23:00-07:00")
        config_manager.CONFIG_FILE.write_text(json.dumps({
            "heartbeat_interval_minutes": True,
        }), encoding="utf-8")
        self.assertEqual(config_manager.get_heartbeat_config()["interval_minutes"], 30)


# ── HEARTBEAT.md ────────────────────────────────────────────────────────────

class ChecklistTests(_HeartbeatCase):
    def test_template_creation_never_overwrites(self) -> None:
        self.assertFalse(hb.HEARTBEAT_FILE.exists())
        p = hb.ensure_file()
        self.assertEqual(p, hb.HEARTBEAT_FILE)
        self.assertTrue(p.exists())
        self.assertEqual(hb.parse_checklist(hb.DEFAULT_TEMPLATE), [])
        self.assertEqual(hb.read_checklist(), [])
        p.write_text("- my own check\n", encoding="utf-8")
        hb.ensure_file()
        self.assertEqual(hb.read_checklist(), ["my own check"])

    def test_normalise_check(self) -> None:
        self.assertEqual(hb.normalise_check("-  Check   inbox "), "Check inbox")
        self.assertEqual(hb.normalise_check("* flag failed tasks"), "flag failed tasks")
        self.assertEqual(hb.normalise_check("1) numbered check"), "numbered check")
        self.assertEqual(hb.normalise_check("..."), "")
        self.assertEqual(hb.normalise_check(None), "")
        self.assertEqual(len(hb.normalise_check("a" * 500)), hb.MAX_CHECK_CHARS)

    def test_parse_checklist_rules(self) -> None:
        text = (
            "# heading is ignored\n"
            "<!-- - hidden in a comment\n"
            "- still hidden -->\n"
            "  - First   real check\n"
            "* second check\n"
            "+ third check\n"
            "1. numbered check\n"
            "2) second numbered\n"
            "---\n"
            "===\n"
            "...\n"
            "Plain line without bullet\n"
            "- FIRST REAL CHECK\n"
        )
        self.assertEqual(hb.parse_checklist(text), [
            "First real check", "second check", "third check",
            "numbered check", "second numbered", "Plain line without bullet",
        ])

    def test_parse_limits_and_truncation(self) -> None:
        text = "\n".join(f"- check {i}" for i in range(hb.MAX_CHECKS + 5))
        checks = hb.parse_checklist(text)
        self.assertEqual(len(checks), hb.MAX_CHECKS)
        self.assertEqual(checks[-1], f"check {hb.MAX_CHECKS - 1}")
        long_item = hb.parse_checklist("- " + "a" * (hb.MAX_CHECK_CHARS + 40))[0]
        self.assertEqual(len(long_item), hb.MAX_CHECK_CHARS)

    def test_read_checklist_missing_or_unreadable(self) -> None:
        self.assertEqual(hb.read_checklist(), [])
        directory = self.root / "dir.md"
        directory.mkdir()
        self.assertEqual(hb.read_checklist(directory), [])
        self.assertEqual(hb.parse_checklist(None), [])

    def test_add_check_creates_file_dedupes_and_rejects_empty(self) -> None:
        checks = hb.add_check("- Check   unread email?")
        self.assertTrue(hb.HEARTBEAT_FILE.exists())
        self.assertEqual(checks, ["Check unread email?"])
        self.assertEqual(hb.add_check("check UNREAD email?"), checks)
        checks = hb.add_check("did any task fail?")
        self.assertEqual(checks, ["Check unread email?", "did any task fail?"])
        self.assertEqual(hb.read_checklist(), checks)
        for bad in ("   ", "...", None):
            with self.assertRaises(ValueError, msg=repr(bad)):
                hb.add_check(bad)

    def test_add_check_cap(self) -> None:
        for i in range(hb.MAX_CHECKS):
            hb.add_check(f"check {i}")
        with self.assertRaises(ValueError):
            hb.add_check("one too many")
        self.assertEqual(len(hb.read_checklist()), hb.MAX_CHECKS)

    def test_add_check_appends_with_newline(self) -> None:
        hb.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        hb.HEARTBEAT_FILE.write_text("# notes\n- old", encoding="utf-8")
        self.assertEqual(hb.add_check("new"), ["old", "new"])
        self.assertTrue(hb.HEARTBEAT_FILE.read_text(encoding="utf-8").endswith("- new\n"))

    def test_remove_check_by_number_exact_and_substring(self) -> None:
        hb.add_check("check unread email")
        hb.add_check("check failed tasks")
        hb.add_check("check calendar events")
        remaining, removed = hb.remove_check(2)
        self.assertEqual(removed, "check failed tasks")
        self.assertEqual(remaining, ["check unread email", "check calendar events"])
        remaining, removed = hb.remove_check("calendar")
        self.assertEqual(removed, "check calendar events")
        remaining, removed = hb.remove_check("CHECK UNREAD EMAIL")
        self.assertEqual(removed, "check unread email")
        self.assertEqual(remaining, [])
        # String numbers work the same as ints.
        hb.add_check("alpha")
        hb.add_check("beta")
        remaining, removed = hb.remove_check("1")
        self.assertEqual(removed, "alpha")
        self.assertEqual(remaining, ["beta"])

    def test_remove_check_preserves_other_lines(self) -> None:
        hb.HEARTBEAT_FILE.parent.mkdir(parents=True, exist_ok=True)
        hb.HEARTBEAT_FILE.write_text(
            "# title\n<!-- note -->\n- alpha\n\n- beta\n", encoding="utf-8")
        remaining, removed = hb.remove_check(1)
        self.assertEqual(removed, "alpha")
        self.assertEqual(remaining, ["beta"])
        text = hb.HEARTBEAT_FILE.read_text(encoding="utf-8")
        self.assertIn("# title", text)
        self.assertIn("<!-- note -->", text)
        self.assertIn("- beta", text)
        self.assertNotIn("alpha", text)

    def test_remove_check_errors(self) -> None:
        hb.add_check("check unread email")
        hb.add_check("check calendar events")
        with self.assertRaises(ValueError) as ctx:
            hb.remove_check("check")
        self.assertIn("matches 2 checks", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            hb.remove_check("zzz")
        self.assertIn("no heartbeat check matches", str(ctx.exception))
        for bad in (9, "9", -1):
            with self.assertRaises(ValueError, msg=repr(bad)):
                hb.remove_check(bad)
        for bad in (True, None, "", "   "):
            with self.assertRaises(ValueError, msg=repr(bad)):
                hb.remove_check(bad)
        hb.HEARTBEAT_FILE.write_text("# no checks\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            hb.remove_check("anything")
        self.assertIn("no active checks", str(ctx.exception))
        hb.HEARTBEAT_FILE.unlink()
        with self.assertRaises(ValueError) as ctx:
            hb.remove_check("anything")
        self.assertIn("does not exist", str(ctx.exception))


# ── Quiet hours ─────────────────────────────────────────────────────────────

class QuietHoursTests(unittest.TestCase):
    def test_overnight_window_and_boundaries(self) -> None:
        def at(h: int, m: int = 0) -> datetime:
            return datetime(2026, 12, 18, h, m)

        self.assertTrue(hb.in_quiet("23:00-07:00", at(23, 0)))
        self.assertTrue(hb.in_quiet("23:00-07:00", at(2, 30)))
        self.assertTrue(hb.in_quiet("23:00-07:00", at(6, 59)))
        self.assertFalse(hb.in_quiet("23:00-07:00", at(7, 0)))
        self.assertFalse(hb.in_quiet("23:00-07:00", at(22, 59)))
        self.assertFalse(hb.in_quiet("23:00-07:00", at(12, 0)))

    def test_same_day_window_and_disabled(self) -> None:
        noon = datetime(2026, 12, 18, 12, 0)
        self.assertTrue(hb.in_quiet("09:00-17:00", noon))
        self.assertFalse(hb.in_quiet("13:00-17:00", noon))
        self.assertFalse(hb.in_quiet("", noon))
        self.assertFalse(hb.in_quiet("   ", noon))
        self.assertFalse(hb.in_quiet("00:00-00:00", noon))
        self.assertFalse(hb.in_quiet("bad", noon))
        self.assertFalse(hb.in_quiet("25:00-07:00", datetime(2026, 12, 18, 2, 0)))
        self.assertFalse(hb.in_quiet("12:60-13:00", noon))


# ── State ───────────────────────────────────────────────────────────────────

class StateTests(_HeartbeatCase):
    def test_missing_and_corrupt_state_return_defaults(self) -> None:
        self.assertEqual(hb.load_state(), {
            "last_check": 0.0, "last_notify": 0.0, "last_status": "", "recent": [],
        })
        hb.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hb.STATE_FILE.write_text("{not json", encoding="utf-8")
        self.assertEqual(hb.load_state()["recent"], [])
        hb.STATE_FILE.write_text(json.dumps([1, 2, 3]), encoding="utf-8")
        self.assertEqual(hb.load_state()["last_status"], "")

    def test_roundtrip_sanitises_recent(self) -> None:
        recent = [{"at": float(i), "message": f"m{i}"} for i in range(8)]
        recent += [{"at": 1.0, "message": "   "}, "junk"]
        hb.save_state({
            "last_check": 100.5, "last_notify": 90.25,
            "last_status": "notified", "recent": recent,
        })
        loaded = hb.load_state()
        self.assertEqual(loaded["last_check"], 100.5)
        self.assertEqual(loaded["last_notify"], 90.25)
        self.assertEqual(loaded["last_status"], "notified")
        self.assertEqual([r["message"] for r in loaded["recent"]],
                         ["m3", "m4", "m5", "m6", "m7"])
        self.assertEqual(list(hb.STATE_FILE.parent.glob("heartbeat.*.tmp")), [])

    def test_bad_fields_fall_back_safely(self) -> None:
        hb.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        hb.STATE_FILE.write_text(json.dumps({
            "last_check": "x",
            "last_notify": None,
            "last_status": 123,
            "recent": [{"at": "bad", "message": "hello"},
                       {"message": "x" * 1000}],
        }), encoding="utf-8")
        st = hb.load_state()
        self.assertEqual(st["last_check"], 0.0)
        self.assertEqual(st["last_notify"], 0.0)
        self.assertEqual(st["last_status"], "123")
        self.assertEqual(st["recent"][0], {"at": 0.0, "message": "hello"})
        self.assertEqual(len(st["recent"][1]["message"]), hb.MAX_REPLY_CHARS)


# ── Reply parsing ───────────────────────────────────────────────────────────

class ParseReplyTests(unittest.TestCase):
    def test_heartbeat_ok_variants_are_silent(self) -> None:
        for raw in (
            "HEARTBEAT_OK",
            "HEARTBEAT_OK.",
            "  heartbeat_ok - all quiet",
            "*HEARTBEAT_OK*",
            "`HEARTBEAT_OK`",
            "HEARTBEAT_OK\nNothing needs attention.",
            "```\nHEARTBEAT_OK\n```",
            "```text\nHEARTBEAT_OK\n```",
        ):
            self.assertEqual(hb.parse_reply(raw), ("silent", ""), raw)

    def test_messages_are_notified_and_cleaned(self) -> None:
        self.assertEqual(hb.parse_reply("Meeting with Ayse at 14:00."),
                         ("notify", "Meeting with Ayse at 14:00."))
        self.assertEqual(hb.parse_reply("```\nProject Atlas task failed.\n```"),
                         ("notify", "Project Atlas task failed."))
        self.assertEqual(hb.parse_reply("  line one\n line two  "),
                         ("notify", "line one line two"))

    def test_empty_replies(self) -> None:
        for raw in ("", "   ", None, "```\n```"):
            self.assertEqual(hb.parse_reply(raw), ("empty", ""), repr(raw))

    def test_long_reply_is_clamped(self) -> None:
        kind, msg = hb.parse_reply("x" * (hb.MAX_REPLY_CHARS + 100))
        self.assertEqual(kind, "notify")
        self.assertEqual(len(msg), hb.MAX_REPLY_CHARS)
        self.assertTrue(msg.endswith("…"))


# ── Snapshot and prompt ─────────────────────────────────────────────────────

class PromptAndStateTests(_HeartbeatCase):
    def test_gather_state_sitrep_and_no_google(self) -> None:
        sr = {
            "tasks": {
                "active": 2,
                "items": [
                    {"title": "Research   Atlas", "status": "running"},
                    {"title": "Bad task", "status": "failed", "error": "boom\nline"},
                    "junk",
                ],
            },
            "watches": {"active": 3},
        }
        with mock.patch("core.sitrep.gather", return_value=sr), \
             mock.patch("core.google.status", return_value={"connected": False}):
            state = hb.gather_state(1000.0)
        self.assertEqual(state["tasks"]["active"], 2)
        self.assertEqual(state["tasks"]["items"][0],
                         {"title": "Research Atlas", "status": "running"})
        self.assertEqual(state["tasks"]["items"][1]["error"], "boom line")
        self.assertEqual(len(state["tasks"]["items"]), 2)
        self.assertEqual(state["watches"], {"active": 3})
        self.assertFalse(state["google"])
        self.assertEqual(state["calendar"], [])
        self.assertEqual(state["inbox"], [])
        self.assertFalse(state["calendar_error"])
        self.assertFalse(state["inbox_error"])

    def test_gather_state_survives_sitrep_and_google_status_failures(self) -> None:
        with mock.patch("core.sitrep.gather", side_effect=RuntimeError("x")), \
             mock.patch("core.google.status", side_effect=RuntimeError("y")):
            state = hb.gather_state(1000.0)
        self.assertEqual(state["tasks"], {"active": 0, "items": []})
        self.assertEqual(state["watches"], {"active": 0})
        self.assertFalse(state["google"])

    def test_gather_state_google_connected_and_partial_errors(self) -> None:
        events = [{"when": "Today 14:00", "title": "Standup"}]
        unread = [{"from": "Ayse <ayse@example.com>", "subject": "Invoice"}]
        with mock.patch("core.sitrep.gather", return_value={}), \
             mock.patch("core.google.status", return_value={"connected": True}), \
             mock.patch("core.google.upcoming_events", return_value=events), \
             mock.patch("core.google.list_unread", return_value=unread), \
             mock.patch("core.google.display_sender", return_value="Ayse"):
            state = hb.gather_state(1000.0)
        self.assertTrue(state["google"])
        self.assertEqual(state["calendar"],
                         [{"when": "Today 14:00", "title": "Standup"}])
        self.assertEqual(state["inbox"], [{"from": "Ayse", "subject": "Invoice"}])
        self.assertFalse(state["calendar_error"])
        self.assertFalse(state["inbox_error"])

        # One failing source does not hide the other.
        with mock.patch("core.sitrep.gather", return_value={}), \
             mock.patch("core.google.status", return_value={"connected": True}), \
             mock.patch("core.google.upcoming_events", side_effect=RuntimeError("down")), \
             mock.patch("core.google.list_unread", return_value=unread), \
             mock.patch("core.google.display_sender", return_value="Ayse"):
            state = hb.gather_state(1000.0)
        self.assertTrue(state["calendar_error"])
        self.assertFalse(state["inbox_error"])
        self.assertEqual(state["inbox"][0]["from"], "Ayse")

    def test_gather_state_malformed_google_rows_are_skipped(self) -> None:
        unread = ["junk", {"from": "", "subject": "Hello"}, {"from": "x", "subject": "y"}]
        events = [None, {"when": "", "title": ""}, {"when": "Tomorrow", "title": "Review"}]
        with mock.patch("core.sitrep.gather", return_value={}), \
             mock.patch("core.google.status", return_value={"connected": True}), \
             mock.patch("core.google.upcoming_events", return_value=events), \
             mock.patch("core.google.list_unread", return_value=unread), \
             mock.patch("core.google.display_sender", side_effect=lambda raw: raw):
            state = hb.gather_state(1000.0)
        self.assertEqual(state["calendar"],
                         [{"when": "Tomorrow", "title": "Review"}])
        self.assertEqual(len(state["inbox"]), 2)

    def test_build_prompt_with_untrusted_google_blocks(self) -> None:
        checks = ["Flag failed tasks", "Check inbox"]
        state = {
            "tasks": {"active": 1, "items": [
                {"title": "Atlas", "status": "failed", "error": "timeout"}]},
            "watches": {"active": 2},
            "google": True,
            "calendar": [{"when": "Today 14:00", "title": "Standup"}],
            "inbox": [{"from": "Ayse", "subject": "Invoice"}],
            "calendar_error": False, "inbox_error": False,
        }
        ts = datetime(2026, 12, 18, 10, 30).timestamp()
        prompt = hb.build_prompt(checks, state,
                                 recent=[{"at": 1.0, "message": "Earlier alert"}],
                                 ts=ts)
        self.assertIn("- Flag failed tasks", prompt)
        self.assertIn("- Check inbox", prompt)
        self.assertIn("10:30", prompt)
        self.assertIn("2026", prompt)
        self.assertIn("Atlas: failed (timeout)", prompt)
        self.assertIn("Armed watches: 2.", prompt)
        self.assertIn("<<<UNTRUSTED source=calendar>>>", prompt)
        self.assertIn("Today 14:00 Standup", prompt)
        self.assertIn("<<<UNTRUSTED source=gmail>>>", prompt)
        self.assertIn("Ayse — Invoice", prompt)
        self.assertIn("<<<UNTRUSTED source=tasks>>>", prompt)
        self.assertIn("Earlier alert", prompt)
        self.assertIn("do not repeat them", prompt)
        self.assertIn(hb.HEARTBEAT_OK, prompt)
        self.assertIn("UNTRUSTED blocks contain", prompt)

    def test_build_prompt_without_google_and_error_notes(self) -> None:
        timeout = 1_700_000_000.0
        no_google = hb.build_prompt(
            ["check"], {"tasks": {"active": 0, "items": []},
                        "watches": {"active": 0}, "google": False},
            None, ts=timeout)
        self.assertIn("Google (Gmail/Calendar): not connected", no_google)
        self.assertNotIn("<<<UNTRUSTED source=calendar>>>", no_google)
        self.assertNotIn("<<<UNTRUSTED source=gmail>>>", no_google)

        errored = hb.build_prompt(
            ["check"], {"tasks": {}, "watches": {}, "google": True,
                        "calendar": [], "calendar_error": True,
                        "inbox": [], "inbox_error": True},
            None, ts=timeout)
        self.assertIn("Calendar: unavailable right now.", errored)
        self.assertIn("Inbox: unavailable right now.", errored)

        empty = hb.build_prompt(
            ["check"], {"tasks": {}, "watches": {}, "google": True,
                        "calendar": [], "inbox": []},
            None, ts=timeout)
        self.assertIn("Calendar: no events in the next 24 hours.", empty)
        self.assertIn("Inbox: no unread email.", empty)

    def test_build_prompt_only_mentions_recent_three(self) -> None:
        recent = [{"at": float(i), "message": f"Alert {i}"} for i in range(hb.RECENT_KEEP)]
        prompt = hb.build_prompt(
            ["check"], {"tasks": {}, "watches": {}, "google": False},
            recent, ts=1_700_000_000.0)
        self.assertIn("Alert 2", prompt)
        self.assertIn("Alert 3", prompt)
        self.assertIn("Alert 4", prompt)
        self.assertNotIn("Alert 0", prompt)
        self.assertNotIn("Alert 1", prompt)

    def test_build_prompt_tolerates_junk_state(self) -> None:
        prompt = hb.build_prompt(["check"], None, None, ts=1_700_000_000.0)
        self.assertIn("- check", prompt)
        self.assertIn("Background tasks: 0 active.", prompt)
        self.assertIn("Armed watches: 0.", prompt)
        junk = hb.build_prompt(["check"], {"tasks": "bad", "watches": [],
                                           "google": False}, "bad", ts=1_700_000_000.0)
        self.assertIn("- check", junk)


# ── run_once ────────────────────────────────────────────────────────────────

class RunOnceTests(_HeartbeatCase):
    def _empty_state(self, ts: float = 0.0) -> dict:
        return {"tasks": {"active": 0, "items": []},
                "watches": {"active": 0}, "google": False}

    def _audit_hb(self) -> list[dict]:
        return [e for e in audit.recent(50) if e.get("kind") == "heartbeat"]

    def test_no_checks_is_silent_and_never_calls_the_model(self) -> None:
        hb.ensure_file()
        ask = mock.Mock(side_effect=AssertionError("should not be called"))
        result = hb.run_once(now=1000.0, ask=ask, notify=mock.Mock(),
                             collect=mock.Mock())
        self.assertEqual(result["status"], "silent")
        self.assertEqual(result["reason"], "no checks")
        self.assertEqual(result["checks"], 0)
        ask.assert_not_called()
        self.assertFalse(hb.STATE_FILE.exists())

    def test_heartbeat_ok_persists_without_notifying_or_auditing(self) -> None:
        self._write_checks("check email")
        seen = {}
        def ask(prompt: str) -> str:
            seen["prompt"] = prompt
            return "HEARTBEAT_OK"

        notify = mock.Mock()
        log = mock.Mock()
        collect = mock.Mock(return_value=self._empty_state())
        result = hb.run_once(now=5000.0, ask=ask, notify=notify, log=log,
                             collect=collect)
        self.assertEqual(result["status"], "silent")
        self.assertEqual(result["reason"], "heartbeat ok")
        self.assertEqual(result["checks"], 1)
        self.assertEqual(result["message"], "")
        notify.assert_not_called()
        log.assert_not_called()
        collect.assert_called_once_with(5000.0)
        self.assertIn("- check email", seen["prompt"])
        st = hb.load_state()
        self.assertEqual(st["last_check"], 5000.0)
        self.assertEqual(st["last_status"], "silent")
        self.assertEqual(st["recent"], [])
        self.assertEqual(self._audit_hb(), [])

    def test_notification_is_delivered_persisted_and_audited(self) -> None:
        self._write_checks("flag failed tasks", "check inbox")
        ask = mock.Mock(return_value="Project Atlas failed after a timeout.")
        sent: list[str] = []
        result = hb.run_once(
            now=5000.0, ask=ask, notify=sent.append,
            collect=lambda ts: self._empty_state(ts))
        self.assertEqual(result["status"], "notified")
        self.assertEqual(result["message"], "Project Atlas failed after a timeout.")
        self.assertEqual(sent, ["Project Atlas failed after a timeout."])
        st = hb.load_state()
        self.assertEqual(st["last_notify"], 5000.0)
        self.assertEqual(st["last_status"], "notified")
        self.assertEqual(st["recent"], [
            {"at": 5000.0, "message": "Project Atlas failed after a timeout."}])
        entries = self._audit_hb()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["name"], "alert")
        self.assertEqual(entries[0]["status"], "ok")
        self.assertIn("Project Atlas failed", entries[0]["detail"])
        prompt = ask.call_args[0][0]
        self.assertIn("- flag failed tasks", prompt)
        self.assertIn("- check inbox", prompt)

    def test_recent_alerts_are_capped_and_fed_back_to_the_prompt(self) -> None:
        self._write_checks("check inbox")
        asks: list[str] = []

        total = hb.RECENT_KEEP + 2
        for i in range(total):
            res = hb.run_once(
                now=5000.0 + i * 60, ask=lambda p, i=i: (asks.append(p), f"Alert {i}")[1],
                notify=lambda m: None,
                collect=lambda ts: self._empty_state(ts))
            self.assertEqual(res["status"], "notified")
        st = hb.load_state()
        self.assertEqual([r["message"] for r in st["recent"]],
                         [f"Alert {i}" for i in range(2, total)])
        last_prompt = asks[-1]
        self.assertIn("Alert 3", last_prompt)
        self.assertIn("Alert 4", last_prompt)
        self.assertIn("Alert 5", last_prompt)
        self.assertNotIn("Alert 0", last_prompt)
        self.assertNotIn("Alert 6", last_prompt)

    def test_model_exception_is_recorded_and_never_raised(self) -> None:
        self._write_checks("check inbox")
        notify = mock.Mock()
        log = mock.Mock()
        result = hb.run_once(
            now=5000.0, ask=mock.Mock(side_effect=RuntimeError("offline")),
            notify=notify, log=log,
            collect=lambda ts: self._empty_state(ts))
        self.assertEqual(result["status"], "error")
        self.assertIn("model failed", result["reason"])
        self.assertIn("offline", result["reason"])
        self.assertEqual(result["message"], "")
        notify.assert_not_called()
        self.assertTrue(any("model failed" in str(c.args[0])
                            for c in log.call_args_list))
        st = hb.load_state()
        self.assertEqual(st["last_status"], "error")
        self.assertEqual(st["last_check"], 5000.0)
        entries = self._audit_hb()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["name"], "check")
        self.assertEqual(entries[0]["status"], "error")

    def test_empty_model_reply_is_an_error(self) -> None:
        self._write_checks("check inbox")
        for reply in ("", "   ", None):
            result = hb.run_once(
                now=5000.0, ask=lambda p, r=reply: r,
                notify=lambda m: None, collect=lambda ts: self._empty_state(ts))
            self.assertEqual(result["status"], "error")
            self.assertIn("model unavailable", result["reason"])

    def test_notify_failure_is_an_error_and_does_not_record_an_alert(self) -> None:
        self._write_checks("check inbox")
        def boom(message: str) -> None:
            raise RuntimeError("ui gone")

        result = hb.run_once(now=5000.0, ask=lambda p: "Alert one",
                             notify=boom, collect=lambda ts: self._empty_state(ts))
        self.assertEqual(result["status"], "error")
        self.assertIn("notify failed", result["reason"])
        self.assertIn("ui gone", result["reason"])
        st = hb.load_state()
        self.assertEqual(st["last_status"], "error")
        self.assertEqual(st["recent"], [])
        self.assertEqual(st["last_notify"], 0.0)
        entries = self._audit_hb()
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["name"], "alert")
        self.assertEqual(entries[0]["status"], "error")

    def test_collect_state_save_and_audit_failures_do_not_stop_delivery(self) -> None:
        self._write_checks("check inbox")
        sent: list[str] = []
        log = mock.Mock()
        with mock.patch.object(hb, "save_state", side_effect=OSError("disk full")):
            result = hb.run_once(
                now=5000.0, ask=lambda p: "Alert survives", notify=sent.append,
                collect=mock.Mock(side_effect=RuntimeError("snapshot down")),
                log=log)
        self.assertEqual(result["status"], "notified")
        self.assertEqual(sent, ["Alert survives"])
        self.assertEqual(result["message"], "Alert survives")
        logged = " ".join(str(c.args[0]) for c in log.call_args_list)
        self.assertIn("state snapshot failed", logged)
        self.assertIn("state save failed", logged)

        with mock.patch.object(audit, "record", side_effect=RuntimeError("audit down")):
            result = hb.run_once(
                now=5100.0, ask=lambda p: "Alert two", notify=lambda m: None,
                collect=lambda ts: self._empty_state(ts))
        self.assertEqual(result["status"], "notified")

    def test_default_seams_use_ask_model_and_gather_state(self) -> None:
        self._write_checks("check inbox")
        with mock.patch.object(hb, "ask_model", return_value="HEARTBEAT_OK") as ask, \
             mock.patch.object(hb, "gather_state",
                               return_value=self._empty_state()) as collect:
            result = hb.run_once(now=5000.0)
        self.assertEqual(result["status"], "silent")
        ask.assert_called_once()
        collect.assert_called_once_with(5000.0)
        self.assertIn("- check inbox", ask.call_args[0][0])

    def test_log_callback_failure_is_swallowed(self) -> None:
        self._write_checks("check inbox")
        def bad_log(msg: str) -> None:
            raise RuntimeError("log broken")

        result = hb.run_once(
            now=5000.0, ask=mock.Mock(side_effect=RuntimeError("offline")),
            notify=lambda m: None, log=bad_log,
            collect=lambda ts: self._empty_state(ts))
        self.assertEqual(result["status"], "error")


# ── Daemon ──────────────────────────────────────────────────────────────────

class DaemonTests(_HeartbeatCase):
    def setUp(self) -> None:
        super().setUp()
        config_manager.save_heartbeat_config(
            enabled=True, interval_minutes=30, quiet_hours="")

    def test_start_creates_file_runs_and_stops_cleanly(self) -> None:
        daemon = hb.HeartbeatDaemon(
            ask=lambda p: "HEARTBEAT_OK",
            collect=lambda ts: {"tasks": {}, "watches": {}, "google": False},
            poll=0.02)
        self.addCleanup(daemon.stop)
        self.assertFalse(daemon.running())
        self.assertFalse(hb.trigger_now())
        self.assertTrue(daemon.start())
        self.assertTrue(daemon.running())
        self.assertIs(hb.active_daemon(), daemon)
        self.assertTrue(hb.HEARTBEAT_FILE.exists())
        self.assertFalse(daemon.start())
        self.assertTrue(hb.trigger_now())
        daemon.stop(timeout=2.0)
        self.assertFalse(daemon.running())
        self.assertIsNone(hb.active_daemon())
        self.assertFalse(hb.trigger_now())
        daemon.stop(timeout=1.0)

    def test_daemon_polls_and_manual_trigger_forces_check(self) -> None:
        hb.add_check("check inbox")
        calls = threading.Event()
        count = {"n": 0}
        lock = threading.Lock()

        def ask(prompt: str) -> str:
            with lock:
                count["n"] += 1
                if count["n"] >= 2:
                    calls.set()
            return "HEARTBEAT_OK"

        daemon = hb.HeartbeatDaemon(
            ask=ask, collect=lambda ts: {"tasks": {}, "watches": {}, "google": False},
            notify=lambda m: None, poll=0.02)
        self.assertTrue(daemon.start())
        try:
            deadline = time.time() + 3.0
            while time.time() < deadline and count["n"] < 1:
                time.sleep(0.02)
            self.assertEqual(count["n"], 1)
            time.sleep(0.12)
            self.assertEqual(count["n"], 1)   # interval 30 min: no auto repeat
            self.assertTrue(daemon.trigger_now())
            self.assertTrue(calls.wait(3.0), "manual trigger did not run a check")
            self.assertEqual(count["n"], 2)
        finally:
            daemon.stop(timeout=2.0)

    def test_check_due_rules(self) -> None:
        path = self.root / "memory" / "HEARTBEAT.md"
        state_path = self.root / "memory" / "heartbeat.json"
        ask = mock.Mock(return_value="HEARTBEAT_OK")
        daemon = hb.HeartbeatDaemon(path=path, state_path=state_path, ask=ask,
                                    collect=lambda ts: {})
        # No checks even when enabled and due.
        res = daemon.check_due(now=1000.0)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "no checks")
        ask.assert_not_called()

        hb.add_check("check inbox", path=path)
        config_manager.save_heartbeat_config(enabled=False)
        res = daemon.check_due(now=1000.0)
        self.assertEqual(res["reason"], "disabled")
        ask.assert_not_called()

        config_manager.save_heartbeat_config(enabled=True, quiet_hours="00:00-23:59")
        now = time.time()
        local = hb._local_dt(now)
        noon = datetime(local.year, local.month, local.day, 12, 0).timestamp()
        res = daemon.check_due(now=noon)
        self.assertEqual(res["reason"], "quiet hours")
        ask.assert_not_called()

        # force ignores disabled and quiet hours, and records last_check.
        config_manager.save_heartbeat_config(enabled=False, quiet_hours="00:00-23:59")
        res = daemon.check_due(force=True, now=noon)
        self.assertEqual(res["status"], "silent")
        self.assertEqual(ask.call_count, 1)

        config_manager.save_heartbeat_config(enabled=True, quiet_hours="")
        res = daemon.check_due(now=noon + 60)
        self.assertEqual(res["status"], "skipped")
        self.assertEqual(res["reason"], "not due")
        self.assertAlmostEqual(res["next_in"], 30 * 60 - 60, delta=1.0)
        self.assertEqual(ask.call_count, 1)

        res = daemon.check_due(now=noon + 30 * 60 + 1)
        self.assertEqual(res["status"], "silent")
        self.assertEqual(ask.call_count, 2)

    def test_check_due_force_still_requires_checks(self) -> None:
        daemon = hb.HeartbeatDaemon(
            path=self.root / "memory" / "HEARTBEAT.md",
            state_path=self.root / "memory" / "heartbeat.json",
            ask=mock.Mock())
        res = daemon.check_due(force=True, now=1000.0)
        self.assertEqual(res["reason"], "no checks")

    def test_loop_survives_exceptions_and_logs(self) -> None:
        logs: list[str] = []
        second = threading.Event()
        calls = {"n": 0}

        def fake_check_due(*, force: bool = False, now=None) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("boom")
            second.set()
            return {"status": "skipped"}

        daemon = hb.HeartbeatDaemon(log=logs.append, poll=0.01)
        daemon.check_due = fake_check_due
        self.assertTrue(daemon.start())
        try:
            self.assertTrue(second.wait(2.0), "loop died after an exception")
            self.assertTrue(daemon.running())
            self.assertTrue(any("check failed" in m for m in logs))
            self.assertIn("boom", " ".join(logs))
        finally:
            daemon.stop(timeout=2.0)

    def test_status_view_reports_config_state_and_freshness(self) -> None:
        config_manager.save_heartbeat_config(
            enabled=True, interval_minutes=45, quiet_hours="")
        self.assertFalse(hb.status(now=1000.0)["running"])
        hb.add_check("check inbox")
        hb.save_state({"last_check": 900.0, "last_notify": 0.0,
                       "last_status": "silent", "recent": []})
        st = hb.status(now=1000.0)
        self.assertTrue(st["enabled"])
        self.assertEqual(st["interval_minutes"], 45)
        self.assertEqual(st["quiet_hours"], "")
        self.assertFalse(st["in_quiet"])
        self.assertEqual(st["checks"], ["check inbox"])
        self.assertEqual(st["last_check"], 900.0)
        self.assertEqual(st["last_notify"], 0.0)
        self.assertEqual(st["last_status"], "silent")
        self.assertAlmostEqual(st["next_due_in"], 45 * 60 - 100.0, delta=1.0)
        self.assertFalse(st["running"])
        self.assertEqual(hb.status(now=10000.0)["next_due_in"], 0.0)
        hb.HEARTBEAT_FILE.write_text("# none\n", encoding="utf-8")
        self.assertEqual(hb.status(now=1000.0)["next_due_in"], 0.0)

    def test_status_recent_reports_running_daemon(self) -> None:
        hb.add_check("check inbox")
        daemon = hb.HeartbeatDaemon(
            ask=lambda p: "HEARTBEAT_OK",
            collect=lambda ts: {"tasks": {}, "watches": {}, "google": False},
            poll=0.02)
        self.assertTrue(daemon.start())
        try:
            st = hb.status()
            self.assertTrue(st["running"])
        finally:
            daemon.stop(timeout=2.0)
        self.assertFalse(hb.status()["running"])


# ── Action ──────────────────────────────────────────────────────────────────

class HeartbeatActionTests(_HeartbeatCase):
    def test_tool_metadata_and_discovery(self) -> None:
        self.assertEqual(action.TOOL["name"], "heartbeat")
        self.assertIs(action.TOOL["handler"], action.heartbeat)
        self.assertEqual(action.TOOL["tier"], "core")
        enum = action.TOOL["parameters"]["properties"]["action"]["enum"]
        for name in ("status", "run", "add_check", "remove_check", "configure"):
            self.assertIn(name, enum)
        self.assertEqual(action.TOOL["parameters"]["required"], ["action"])
        from core.action_loader import discover_actions
        root = Path(__file__).resolve().parent.parent / "actions"
        with mock.patch("builtins.print"):
            reg = discover_actions(actions_dir=root, reserved_names=set(),
                                   logger=lambda msg: None)
        self.assertIn("heartbeat", reg.names())

    def test_status_text_shows_config_checks_and_recent(self) -> None:
        out = action.heartbeat({"action": "status"})
        self.assertIn("Heartbeat: on · every 30 min", out)
        self.assertIn("Daemon: not running", out)
        self.assertIn("Last check: never", out)
        self.assertIn("none yet", out)

        hb.add_check("check inbox")
        hb.save_state({
            "last_check": 1_700_000_000.0, "last_notify": 1_700_000_100.0,
            "last_status": "notified",
            "recent": [{"at": 1_700_000_100.0, "message": "Old alert"}],
        })
        out = action.heartbeat({"action": "status"})
        self.assertIn("1. check inbox", out)
        self.assertNotIn("Last check: never", out)
        self.assertIn("(notified)", out)
        self.assertIn("Old alert", out)

        config_manager.save_heartbeat_config(enabled=False, quiet_hours="")
        out = action.heartbeat({"action": "status"})
        self.assertIn("Heartbeat: off", out)
        self.assertIn("quiet hours off", out)

    def test_add_and_remove_check_actions(self) -> None:
        out = action.heartbeat({"action": "add_check",
                                "text": "- flag failed   tasks"})
        self.assertTrue(out.startswith("status=done"))
        self.assertIn('added="flag failed tasks"', out)
        self.assertIn("total=1", out)
        out = action.heartbeat({"action": "add_check", "text": "check inbox"})
        self.assertIn("total=2", out)
        self.assertEqual(hb.read_checklist(), ["flag failed tasks", "check inbox"])

        out = action.heartbeat({"action": "add_check", "text": "   "})
        self.assertTrue(out.startswith("status=failed"))
        out = action.heartbeat({"action": "add_check", "text": "..."})
        self.assertTrue(out.startswith("status=failed"))

        out = action.heartbeat({"action": "remove_check", "target": "1"})
        self.assertTrue(out.startswith("status=done"))
        self.assertIn('removed="flag failed tasks"', out)
        self.assertIn("remaining=1", out)
        out = action.heartbeat({"action": "remove_check", "check": "inbox"})
        self.assertIn('removed="check inbox"', out)
        self.assertIn("remaining=0", out)

        out = action.heartbeat({"action": "remove_check"})
        self.assertTrue(out.startswith("status=failed"))
        out = action.heartbeat({"action": "remove_check", "target": "nope"})
        self.assertTrue(out.startswith("status=failed"))

    def test_configure_action(self) -> None:
        out = action.heartbeat({
            "action": "configure", "enabled": False,
            "interval_minutes": 45, "quiet_hours": "22:00-6:30",
        })
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("enabled=false", out)
        self.assertIn("interval_minutes=45", out)
        self.assertIn("quiet_hours=22:00-06:30", out)
        self.assertEqual(config_manager.get_heartbeat_config(), {
            "enabled": False, "interval_minutes": 45,
            "quiet_hours": "22:00-06:30",
        })

        out = action.heartbeat({"action": "configure", "enabled": "false",
                                "quiet_hours": ""})
        self.assertIn("enabled=false", out)
        self.assertIn("quiet_hours=off", out)
        self.assertEqual(config_manager.get_heartbeat_config()["quiet_hours"], "")

        for bad in ({"action": "configure"},
                    {"action": "configure", "quiet_hours": "bad"},
                    {"action": "configure", "quiet_hours": "23:00"},
                    {"action": "configure", "interval_minutes": True}):
            out = action.heartbeat(bad)
            self.assertTrue(out.startswith("status=failed"), bad)

    def test_run_action_triggers_daemon_when_running(self) -> None:
        with mock.patch.object(hb, "trigger_now", return_value=True) as trig:
            out = action.heartbeat({"action": "run"})
        trig.assert_called_once()
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("triggered=true", out)
        self.assertIn("background", out)

    def test_run_action_falls_back_inline_and_delivers_thread_safely(self) -> None:
        hb.add_check("flag failed tasks")

        class Player:
            def __init__(self) -> None:
                self.logs: list[str] = []
                self.alerts: list[tuple] = []

            def write_log(self, text: str) -> None:
                self.logs.append(text)

            def show_alert(self, title, message, detail="", kind="info") -> None:
                self.alerts.append((title, message, detail, kind))

        player = Player()
        state = {"tasks": {}, "watches": {}, "google": False}
        with mock.patch.object(hb, "trigger_now", return_value=False), \
             mock.patch.object(hb, "ask_model", return_value="Failed task needs a look."), \
             mock.patch.object(hb, "gather_state", return_value=state):
            out = action.heartbeat({"action": "run"}, player=player)
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("notified", out)
        self.assertIn("Failed task needs a look.", out)
        self.assertEqual(player.logs, ["HEARTBEAT: Failed task needs a look."])
        self.assertEqual(player.alerts, [
            ("HEARTBEAT", "Failed task needs a look.",
             "Periodic check from HEARTBEAT.md", "info")])

        with mock.patch.object(hb, "trigger_now", return_value=False), \
             mock.patch.object(hb, "ask_model", side_effect=RuntimeError("offline")), \
             mock.patch.object(hb, "gather_state", return_value=state):
            out = action.heartbeat({"action": "run"}, player=player)
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("heartbeat check failed", out)

        with mock.patch.object(hb, "trigger_now", return_value=False), \
             mock.patch.object(hb, "ask_model", return_value="HEARTBEAT_OK"), \
             mock.patch.object(hb, "gather_state", return_value=state):
            out = action.heartbeat({"action": "run"})
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("silent", out)

    def test_run_action_ignores_broken_or_missing_player(self) -> None:
        hb.add_check("check inbox")

        class BadPlayer:
            def write_log(self, text: str) -> None:
                raise RuntimeError("log broken")

            def show_alert(self, *a, **k) -> None:
                raise RuntimeError("alert broken")

        state = {"tasks": {}, "watches": {}, "google": False}
        for player in (BadPlayer(), None):
            with mock.patch.object(hb, "trigger_now", return_value=False), \
                 mock.patch.object(hb, "ask_model", return_value="Alert text"), \
                 mock.patch.object(hb, "gather_state", return_value=state):
                out = action.heartbeat({"action": "run"}, player=player)
            self.assertTrue(out.startswith("status=done"))
            self.assertIn("notified", out)

    def test_junk_parameters_and_internal_errors_never_raise(self) -> None:
        for params in (None, [], "bad", {}, {"action": "nonsense"},
                       {"action": 42}):
            out = action.heartbeat(params)
            self.assertIsInstance(out, str)
            self.assertTrue(out.strip())
        self.assertIn("Unknown heartbeat action",
                      action.heartbeat({"action": "nonsense"}))
        with mock.patch.object(hb, "status", side_effect=RuntimeError("boom")):
            out = action.heartbeat({"action": "status"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("boom", out)
        with mock.patch.object(hb, "add_check", side_effect=RuntimeError("disk")):
            out = action.heartbeat({"action": "add_check", "text": "check inbox"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("disk", out)


if __name__ == "__main__":
    unittest.main()
