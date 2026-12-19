"""core/briefing.py — what happened while you slept, in one panel.

Pinned here: every section comes from the real subsystems (digest metadata,
temporal graph, workspace journal, sitrep counts); short flickers and old
facts are left out; the markdown stays empty when there is nothing to say so
the news-only greeting is unchanged; and a broken section costs its own line
plus an entry in errors, never the whole briefing.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import audit, briefing, crm, privacy, workspace
from memory import config_manager, consolidate, graph, memory_manager, projection


class _BriefingCase(unittest.TestCase):
    NOW = 1_767_000_000.0   # 2025-12-29 19:20 UTC-ish; only relative dates matter

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-briefing-")
        root = Path(self._tmp.name)
        self._old = {
            "graph": graph.DB_PATH,
            "memory": memory_manager.MEMORY_PATH,
            "proj": projection.OUT_DIR,
            "ws": workspace.DB_PATH,
            "ws_journal": workspace._journal,
            "audit": audit._AUDIT_DIR,
        }
        graph.DB_PATH = root / "knowledge.db"
        memory_manager.MEMORY_PATH = root / "long_term.json"
        projection.OUT_DIR = root / "memory"
        workspace.DB_PATH = root / "workspace.db"
        workspace._journal = None
        audit._AUDIT_DIR = root / "audit"
        audit.clear()
        graph._WAL_READY.clear()
        self._patches = [
            mock.patch.multiple(
                config_manager,
                get_user_name=mock.Mock(return_value="Tony"),
                get_assistant_name=mock.Mock(return_value="JARVIS"),
            ),
            mock.patch.object(privacy, "extra_patterns", return_value=()),
            mock.patch("core.sitrep.gather", return_value={}),
            mock.patch("core.google.status",
                       return_value={"connected": False, "configured": False}),
            mock.patch("core.secondbrain.vault_status",
                       return_value={"configured": False, "exists": False,
                                     "path": ""}),
            mock.patch("core.github.github_status",
                       return_value={"configured": False}),
            mock.patch.object(crm, "CRM_PATH", root / "crm.json"),
        ]
        for p in self._patches:
            p.start()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        for p in reversed(self._patches):
            p.stop()
        graph.DB_PATH = self._old["graph"]
        memory_manager.MEMORY_PATH = self._old["memory"]
        projection.OUT_DIR = self._old["proj"]
        workspace.DB_PATH = self._old["ws"]
        workspace._journal = self._old["ws_journal"]
        audit._AUDIT_DIR = self._old["audit"]
        audit.clear()
        graph._WAL_READY.clear()
        self._tmp.cleanup()

    def _base(self, **over):
        base = {
            "tasks": {"active": 0, "items": []},
            "watches": {"active": 0},
        }
        base.update(over)
        return base

    def _span(self, app, title, start, end):
        snap = {"app": app, "title": title, "available": True,
                "foreground": True, "is_idle": False}
        workspace.observe(snap, now=start)
        workspace.flush(now=end)


class EmptyTests(_BriefingCase):
    def test_nothing_to_say_renders_nothing(self) -> None:
        data = briefing.gather(now=self.NOW)
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["knowledge"]["recent"], [])
        self.assertEqual(briefing.render_markdown(data), "")
        self.assertEqual(briefing.points(data), [])
        self.assertEqual(briefing.render_notes(data), "")
        self.assertFalse(graph.DB_PATH.exists())
        self.assertFalse(workspace.DB_PATH.exists())

    def test_render_helpers_tolerate_none_and_junk(self) -> None:
        self.assertEqual(briefing.render_markdown(None), "")
        self.assertEqual(briefing.points(None), [])
        self.assertEqual(briefing.render_notes("nonsense"), "")
        self.assertEqual(briefing.render_markdown({"digest": {}, "workspace": {}}), "")


class GatherTests(_BriefingCase):
    def test_gather_combines_every_real_source(self) -> None:
        dt, y_start, t_start = briefing._bounds(self.NOW)
        self.assertLess(y_start, t_start)

        graph.set_meta(consolidate.META_LAST_SUMMARY, "You moved to Paris and started Atlas.")
        graph.set_meta(consolidate.META_LAST_THREADS, json.dumps(["Send the spec to Ayse"]))
        graph.remember("User", "lives_in", "Paris", recorded_at=self.NOW - 3600,
                       valid_from=self.NOW - 3600)
        graph.remember("User", "likes", "tea", recorded_at=self.NOW - 30 * 86400,
                       valid_from=self.NOW - 30 * 86400)

        self._span("Code.exe", "main.py", y_start + 3600, y_start + 3600 + 5400)
        self._span("Code.exe", "main.py", t_start + 60, t_start + 660)

        with mock.patch("core.sitrep.gather", return_value=self._base(
            tasks={"active": 2, "items": [
                {"title": "Compare SSDs", "status": "running"},
                {"title": "Old thing", "status": "done"},
            ]},
            watches={"active": 1},
        )):
            data = briefing.gather(now=self.NOW)

        self.assertEqual(data["errors"], {})
        self.assertEqual(data["date"], dt.strftime("%A %d %B %Y"))
        self.assertEqual(data["clock"], dt.strftime("%H:%M"))
        self.assertEqual(data["digest"]["summary"], "You moved to Paris and started Atlas.")
        self.assertEqual(data["digest"]["threads"], ["Send the spec to Ayse"])
        self.assertEqual([r["object"] for r in data["knowledge"]["recent"]], ["Paris"])
        self.assertEqual(data["knowledge"]["stats"]["facts"], 2)
        self.assertEqual([r["app"] for r in data["workspace"]["yesterday"]], ["Code.exe"])
        self.assertEqual(data["workspace"]["yesterday"][0]["seconds"], 5400.0)
        self.assertEqual(data["workspace"]["yesterday"][0]["name"], "Visual Studio Code")
        self.assertEqual(data["workspace"]["today"][0]["seconds"], 600.0)
        self.assertEqual(data["tasks"]["active"], 2)
        self.assertEqual([t["title"] for t in data["tasks"]["items"]], ["Compare SSDs"])
        self.assertEqual(data["watches"]["active"], 1)
        self.assertEqual(data["calendar"], {"connected": False, "events": []})
        self.assertEqual(data["inbox"], {"connected": False, "unread": []})

    def test_failed_sections_are_recorded_and_isolated(self) -> None:
        graph.set_meta(consolidate.META_LAST_SUMMARY, "A summary that survived.")
        with mock.patch("core.sitrep.gather", side_effect=RuntimeError("sitrep down")), \
                mock.patch.object(graph, "stats", side_effect=RuntimeError("graph broken")):
            data = briefing.gather(now=self.NOW)
        self.assertIn("sitrep down", data["errors"]["base"])
        self.assertIn("graph broken", data["errors"]["knowledge"])
        self.assertEqual(data["tasks"], {"active": 0, "items": []})
        self.assertEqual(data["digest"]["summary"], "A summary that survived.")
        self.assertNotIn("digest", data["errors"])

        with mock.patch.object(consolidate, "last_digest", side_effect=RuntimeError("meta")), \
                mock.patch.object(workspace, "summary_since", side_effect=RuntimeError("db")):
            data = briefing.gather(now=self.NOW)
        self.assertIn("meta", data["errors"]["digest"])
        self.assertIn("db", data["errors"]["workspace"])
        self.assertEqual(data["digest"]["text"], "")
        self.assertEqual(data["workspace"], {"yesterday": [], "today": []})

    def test_junk_section_shapes_are_normalised(self) -> None:
        with mock.patch("core.sitrep.gather", return_value={
            "tasks": "not a dict", "watches": [1, 2],
        }):
            data = briefing.gather(now=self.NOW)
        self.assertEqual(data["tasks"], {"active": 0, "items": []})
        self.assertEqual(data["watches"], {"active": 0})

    def test_google_sections_fill_when_connected(self) -> None:
        from core import google
        events = [{"title": "Standup", "time": "09:30", "day": ""},
                  {"title": "Dentist", "time": "14:00", "day": "Tomorrow"}]
        unread = [{"id": "m1", "from": "Ayse Yilmaz <ayse@example.com>",
                   "subject": "Atlas spec", "date": "Mon"},
                  {"id": "m2", "from": "billing@example.com", "subject": "",
                   "date": "Sun"}]
        with mock.patch.object(google, "status", return_value={"connected": True}), \
                mock.patch.object(google, "upcoming_events", return_value=events) as cal, \
                mock.patch.object(google, "list_unread", return_value=unread) as inbox:
            data = briefing.gather(now=self.NOW)
        cal.assert_called_once_with(days=1, limit=6, now=self.NOW)
        inbox.assert_called_once_with(limit=5)
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["calendar"], {"connected": True, "events": [
            {"time": "09:30", "title": "Standup"},
            {"time": "Tomorrow 14:00", "title": "Dentist"},
        ]})
        self.assertEqual(data["inbox"], {"connected": True, "unread": [
            {"from": "Ayse Yilmaz", "subject": "Atlas spec"},
            {"from": "billing@example.com", "subject": ""},
        ]})
        md = briefing.render_markdown(data)
        self.assertIn("## Calendar", md)
        self.assertIn("- 09:30 Standup", md)
        self.assertIn("- Tomorrow 14:00 Dentist", md)
        self.assertIn("## Inbox", md)
        self.assertIn("- Ayse Yilmaz: Atlas spec", md)
        pts = briefing.points(data)
        cal_pt = [p for p in pts if "calendar item" in p]
        self.assertEqual(len(cal_pt), 1)
        self.assertIn("2 calendar items today", cal_pt[0])
        self.assertIn("09:30 Standup", cal_pt[0])
        inbox_pt = [p for p in pts if "unread email" in p]
        self.assertEqual(len(inbox_pt), 1)
        self.assertIn("2 unread emails", inbox_pt[0])
        self.assertIn("Ayse Yilmaz", inbox_pt[0])
        self.assertTrue(inbox_pt[0].startswith("<<<UNTRUSTED source=inbox>>>"))
        self.assertTrue(inbox_pt[0].endswith("<<<END UNTRUSTED>>>"))

    def test_google_section_failure_is_isolated(self) -> None:
        from core import google
        with mock.patch.object(google, "status", return_value={"connected": True}), \
                mock.patch.object(google, "upcoming_events",
                                  side_effect=RuntimeError("calendar down")), \
                mock.patch.object(google, "list_unread",
                                  return_value=[{"from": "Ayse", "subject": "Hi"}]):
            data = briefing.gather(now=self.NOW)
        self.assertIn("calendar down", data["errors"]["calendar"])
        self.assertEqual(data["calendar"], {"connected": False, "events": []})
        self.assertEqual(data["inbox"]["unread"], [{"from": "Ayse", "subject": "Hi"}])
        self.assertNotIn("inbox", data["errors"])


    def test_second_brain_section_lists_recent_obsidian_notes(self) -> None:
        notes = [
            {"path": "Projects/Atlas.md", "title": "Atlas Spec",
             "modified": "2026-12-18T09:00"},
            {"path": "Journal/Today.md", "title": "", "modified": ""},
        ]
        with mock.patch("core.secondbrain.vault_status",
                        return_value={"configured": True, "exists": True,
                                      "path": "D:/Vault"}), \
                mock.patch("core.secondbrain.list_recent_notes",
                           return_value=notes) as recent:
            data = briefing.gather(now=self.NOW)
        recent.assert_called_once_with(limit=5)
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["second_brain"], {
            "configured": True,
            "notes": notes,
        })
        md = briefing.render_markdown(data)
        self.assertIn("## Second brain", md)
        self.assertIn("- Projects/Atlas.md — Atlas Spec "
                      "(modified 2026-12-18T09:00)", md)
        self.assertIn("- Journal/Today.md", md)
        pts = briefing.points(data)
        brain_pts = [p for p in pts
                     if p.startswith("<<<UNTRUSTED source=second-brain>>>")]
        self.assertEqual(len(brain_pts), 1)
        self.assertIn("2 recent Obsidian notes", brain_pts[0])
        self.assertIn("Atlas Spec", brain_pts[0])
        self.assertIn("<<<END UNTRUSTED>>>", brain_pts[0])

    def test_second_brain_section_is_skipped_when_unconfigured(self) -> None:
        with mock.patch("core.secondbrain.list_recent_notes") as recent:
            data = briefing.gather(now=self.NOW)
        recent.assert_not_called()
        self.assertEqual(data["second_brain"],
                         {"configured": False, "notes": []})
        self.assertEqual(data["errors"], {})

    def test_second_brain_failure_is_isolated(self) -> None:
        with mock.patch("core.secondbrain.vault_status",
                        return_value={"configured": True, "exists": True,
                                      "path": "D:/Vault"}), \
                mock.patch("core.secondbrain.list_recent_notes",
                           side_effect=RuntimeError("vault broke")):
            data = briefing.gather(now=self.NOW)
        self.assertIn("vault broke", data["errors"]["second_brain"])
        self.assertEqual(data["second_brain"],
                         {"configured": False, "notes": []})

    def test_github_notifications_fill_when_configured(self) -> None:
        rows = [{"id": "n1", "title": "Review Atlas PR",
                 "type": "PullRequest", "repo": "octo/atlas",
                 "reason": "review_requested",
                 "updated": "2026-12-18T08:00:00Z", "unread": True,
                 "url": "https://github.com/octo/atlas/pulls/12"}]
        with mock.patch("core.github.github_status",
                        return_value={"configured": True}), \
                mock.patch("core.github.notifications",
                           return_value=rows) as notif:
            data = briefing.gather(now=self.NOW)
        notif.assert_called_once_with(limit=5)
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["github"], {"configured": True,
                                          "notifications": rows})
        md = briefing.render_markdown(data)
        self.assertIn("## GitHub", md)
        self.assertIn("- octo/atlas: Review Atlas PR "
                      "(PullRequest, review_requested, 2026-12-18T08:00)", md)
        pts = briefing.points(data)
        gh_pts = [p for p in pts
                  if p.startswith("<<<UNTRUSTED source=github>>>")]
        self.assertEqual(len(gh_pts), 1)
        self.assertIn("1 GitHub notification waiting", gh_pts[0])
        self.assertIn("octo/atlas: Review Atlas PR", gh_pts[0])
        self.assertTrue(gh_pts[0].endswith("<<<END UNTRUSTED>>>"))

    def test_github_notifications_skipped_when_unconfigured(self) -> None:
        with mock.patch("core.github.notifications") as notif:
            data = briefing.gather(now=self.NOW)
        notif.assert_not_called()
        self.assertEqual(data["github"],
                         {"configured": False, "notifications": []})
        self.assertEqual(data["errors"], {})

    def test_github_failure_is_isolated(self) -> None:
        with mock.patch("core.github.github_status",
                        return_value={"configured": True}), \
                mock.patch("core.github.notifications",
                           side_effect=RuntimeError("github down")):
            data = briefing.gather(now=self.NOW)
        self.assertIn("github down", data["errors"]["github"])
        self.assertEqual(data["github"],
                         {"configured": False, "notifications": []})

    def test_crm_due_follow_ups_render_and_speak(self) -> None:
        today = crm.normalise_date("today", now=self.NOW)
        due = crm.add_contact("Priya", company="Atlas", follow_up="today",
                              follow_up_note="Send the spec", now=self.NOW)
        crm.add_contact("Sam", follow_up="tomorrow", now=self.NOW)
        data = briefing.gather(now=self.NOW)
        self.assertEqual(data["errors"], {})
        self.assertEqual(data["crm"]["contacts"], 2)
        self.assertEqual(data["crm"]["due_count"], 1)
        self.assertEqual(len(data["crm"]["due"]), 1)
        row = data["crm"]["due"][0]
        self.assertEqual(row["id"], due["id"])
        self.assertEqual(row["name"], "Priya")
        self.assertEqual(row["company"], "Atlas")
        self.assertEqual(row["follow_up"], today)
        self.assertEqual(row["follow_up_note"], "Send the spec")
        self.assertEqual(row["days_overdue"], 0)
        md = briefing.render_markdown(data)
        self.assertIn("## CRM follow-ups", md)
        self.assertIn("- Priya (Atlas)", md)
        self.assertIn(f"follow-up {today}", md)
        self.assertIn("Send the spec", md)
        self.assertNotIn("Sam", md)
        pts = briefing.points(data)
        crm_pts = [p for p in pts
                   if p.startswith("<<<UNTRUSTED source=crm>>>")]
        self.assertEqual(len(crm_pts), 1)
        self.assertIn("1 CRM follow-up due", crm_pts[0])
        self.assertIn("Priya", crm_pts[0])
        self.assertTrue(crm_pts[0].endswith("<<<END UNTRUSTED>>>"))

    def test_crm_without_due_follow_ups_keeps_briefing_empty(self) -> None:
        crm.add_contact("Sam", follow_up="tomorrow", now=self.NOW)
        data = briefing.gather(now=self.NOW)
        self.assertEqual(data["crm"], {"contacts": 1, "due": [],
                                       "due_count": 0})
        self.assertEqual(briefing.render_markdown(data), "")
        self.assertEqual(briefing.points(data), [])

    def test_crm_failure_is_isolated(self) -> None:
        with mock.patch("core.crm.briefing_section",
                        side_effect=RuntimeError("crm broke")):
            data = briefing.gather(now=self.NOW)
        self.assertIn("crm broke", data["errors"]["crm"])
        self.assertEqual(data["crm"], {"contacts": 0, "due": [],
                                       "due_count": 0})
        self.assertEqual(briefing.render_markdown(data), "")

    def test_crm_briefing_does_not_create_store(self) -> None:
        self.assertFalse(crm.CRM_PATH.exists())
        data = briefing.gather(now=self.NOW)
        self.assertEqual(data["crm"], {"contacts": 0, "due": [],
                                       "due_count": 0})
        self.assertFalse(crm.CRM_PATH.exists())


class RenderTests(_BriefingCase):
    def _full(self):
        dt, y_start, t_start = briefing._bounds(self.NOW)
        graph.set_meta(consolidate.META_LAST_SUMMARY, "You moved to Paris and started Atlas.")
        graph.set_meta(consolidate.META_LAST_THREADS, json.dumps(["Send the spec to Ayse", "Call the bank"]))
        graph.remember("User", "lives_in", "Paris", recorded_at=self.NOW - 3600,
                       valid_from=self.NOW - 3600)
        self._span("Code.exe", "main.py", y_start + 3600, y_start + 3600 + 5400)
        self._span("chrome.exe", "GitHub", y_start + 7200, y_start + 7200 + 60)
        with mock.patch("core.sitrep.gather", return_value=self._base(
            tasks={"active": 1, "items": [{"title": "Compare SSDs", "status": "running"}]},
            watches={"active": 2},
        )):
            return briefing.gather(now=self.NOW)

    def test_markdown_lists_every_section_in_order(self) -> None:
        md = briefing.render_markdown(self._full())
        self.assertTrue(md.startswith("# Morning briefing — "))
        self.assertIn("## While you slept", md)
        self.assertIn("You moved to Paris and started Atlas.", md)
        self.assertIn("**Open threads**", md)
        self.assertIn("- Send the spec to Ayse", md)
        self.assertIn("## New in memory", md)
        self.assertIn("- User · lives_in → Paris", md)
        self.assertIn("## Yesterday on the computer", md)
        self.assertIn("- Visual Studio Code — 1h30m (main.py)", md)
        self.assertNotIn("chrome.exe", md)           # 1-minute flicker skipped
        self.assertIn("## Still active", md)
        self.assertIn("- 1 background task running", md)
        self.assertIn("  - Compare SSDs (running)", md)
        self.assertIn("- 2 watches armed", md)
        order = [md.index(h) for h in ("## While you slept", "## New in memory",
                                       "## Yesterday on the computer", "## Still active")]
        self.assertEqual(order, sorted(order))

    def test_calendar_and_inbox_are_rendered_when_connected(self) -> None:
        data = {
            "date": "Monday 01 January 2027", "clock": "08:00",
            "calendar": {"connected": True, "events": [
                {"time": "09:30", "title": "Standup"},
                {"time": "", "title": "Dentist"},
            ]},
            "inbox": {"connected": True, "unread": [
                {"from": "Ayse", "subject": "Atlas spec"},
                {"from": "Bank", "subject": ""},
            ]},
        }
        md = briefing.render_markdown(data)
        self.assertIn("## Calendar", md)
        self.assertIn("- 09:30 Standup", md)
        self.assertIn("- Dentist", md)
        self.assertIn("## Inbox", md)
        self.assertIn("- Ayse: Atlas spec", md)
        self.assertIn("- Bank", md)

    def test_pluralisation_of_active_items(self) -> None:
        one = briefing.render_markdown({"tasks": {"active": 1}, "watches": {"active": 1}})
        self.assertIn("- 1 background task running", one)
        self.assertIn("- 1 watch armed", one)
        many = briefing.render_markdown({"tasks": {"active": 3}, "watches": {"active": 4}})
        self.assertIn("- 3 background tasks running", many)
        self.assertIn("- 4 watches armed", many)

    def test_points_and_notes_are_spoken_sentences(self) -> None:
        data = self._full()
        pts = briefing.points(data)
        self.assertTrue(pts[0].startswith("While you slept: You moved to Paris"))
        self.assertIn("Open threads: Send the spec to Ayse; Call the bank.", pts)
        self.assertTrue(any(p.startswith("New in memory: User · lives_in → Paris") for p in pts))
        self.assertTrue(any(p == "Yesterday on the computer: Visual Studio Code for 1h30m." for p in pts))
        self.assertIn("1 background task still running.", pts)
        self.assertIn("2 watches armed.", pts)

        notes = briefing.render_notes(data)
        self.assertEqual(notes, "\n".join(pts))
        short = briefing.render_notes(data, max_chars=60)
        self.assertLessEqual(len(short), 60)
        self.assertTrue(short and notes.startswith(short))

    def test_short_workspace_rows_are_not_spoken(self) -> None:
        data = {"workspace": {"yesterday": [
            {"app": "Code.exe", "name": "Visual Studio Code", "seconds": 120.0},
            {"app": "chrome.exe", "name": "Google Chrome", "seconds": 900.0},
        ]}}
        pts = briefing.points(data)
        self.assertEqual(pts, ["Yesterday on the computer: Google Chrome for 15m."])

    def test_fmt_duration(self) -> None:
        self.assertEqual(briefing._fmt_duration(None), "0m")
        self.assertEqual(briefing._fmt_duration(59), "0m")
        self.assertEqual(briefing._fmt_duration(60), "1m")
        self.assertEqual(briefing._fmt_duration(59 * 60), "59m")
        self.assertEqual(briefing._fmt_duration(3600), "1h")
        self.assertEqual(briefing._fmt_duration(3660), "1h01m")
        self.assertEqual(briefing._fmt_duration(9000), "2h30m")


if __name__ == "__main__":
    unittest.main()
