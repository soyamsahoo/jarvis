"""core/workspace.py — the privacy-filtered workspace journal.

Pinned here: spans close on app/title change, idle, sleep gaps and shutdown;
flickers are dropped; a blacklisted window closes the previous span and is
never written (title included) — and the blacklist is re-checked at write time.
"""
from __future__ import annotations

import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import workspace


def _snap(app="Code.exe", title="main.py — Mark-LVII-main", **over):
    out = {"available": True, "foreground": True, "is_idle": False,
           "app": app, "title": title}
    out.update(over)
    return out


class _JournalCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-workspace-")
        self.path = Path(self._tmp.name) / "workspace.db"
        self.j = workspace.Journal(self.path)
        self.addCleanup(self._tmp.cleanup)


class ObserveTests(_JournalCase):
    def test_first_observation_opens_and_flush_stores_the_span(self) -> None:
        self.assertEqual(self.j.observe(_snap(), now=1000.0), "open")
        self.assertEqual(self.j.stats()["spans"], 0)
        self.j.flush(now=1020.0)
        rows = self.j.recent()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["app"], "Code.exe")
        self.assertEqual(rows[0]["title"], "main.py — Mark-LVII-main")
        self.assertEqual(rows[0]["start"], 1000.0)
        self.assertEqual(rows[0]["end"], 1020.0)
        self.assertEqual(rows[0]["seconds"], 20.0)
        self.assertTrue(rows[0]["time"])
        self.assertEqual(self.j.stats()["spans"], 1)
        self.assertEqual(self.j.stats()["seconds"], 20.0)

    def test_same_window_keeps_one_span_open(self) -> None:
        self.assertEqual(self.j.observe(_snap(), now=1000.0), "open")
        self.assertEqual(self.j.observe(_snap(), now=1010.0), "same")
        self.assertEqual(self.j.observe(_snap(), now=1020.0), "same")
        self.j.flush(now=1030.0)
        rows = self.j.recent()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["seconds"], 30.0)

    def test_title_change_closes_old_span_and_opens_a_new_one(self) -> None:
        self.j.observe(_snap(title="main.py"), now=1000.0)
        self.assertEqual(self.j.observe(_snap(title="other.py"), now=1010.0), "open")
        self.j.flush(now=1020.0)
        rows = self.j.recent()
        self.assertEqual([r["title"] for r in rows], ["other.py", "main.py"])
        self.assertEqual([r["seconds"] for r in rows], [10.0, 10.0])
        self.assertEqual(self.j.stats()["spans"], 2)

    def test_short_flicker_is_not_recorded_as_work(self) -> None:
        self.j.observe(_snap(title="main.py"), now=1000.0)
        self.j.observe(_snap(title="tooltip"), now=1000.5)
        self.j.flush(now=1020.0)
        rows = self.j.recent()
        self.assertEqual([r["title"] for r in rows], ["tooltip"])
        self.assertAlmostEqual(rows[0]["seconds"], 19.5, places=1)

    def test_idle_or_unavailable_snapshot_closes_the_span(self) -> None:
        self.j.observe(_snap(), now=1000.0)
        self.assertEqual(self.j.observe(_snap(is_idle=True), now=1012.0), "idle")
        self.j.flush(now=1020.0)
        rows = self.j.recent()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["end"], 1012.0)
        self.assertEqual(rows[0]["seconds"], 12.0)

        self.j.observe(_snap(), now=1100.0)
        self.j.observe(_snap(available=False), now=1105.0)
        self.assertEqual(self.j.stats()["spans"], 2)
        self.assertEqual(self.j.recent()[0]["seconds"], 5.0)

    def test_sleep_gap_closes_at_the_last_seen_tick_not_now(self) -> None:
        self.j.observe(_snap(), now=1000.0)
        self.j.observe(_snap(), now=1010.0)
        self.assertEqual(self.j.observe(_snap(), now=1210.0), "open")
        self.j.flush(now=1220.0)
        rows = self.j.recent()
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["start"], 1210.0)
        self.assertEqual(rows[1]["start"], 1000.0)
        self.assertEqual(rows[1]["end"], 1010.0)
        self.assertEqual(rows[1]["seconds"], 10.0)

    def test_private_window_closes_the_previous_span_and_is_never_recorded(self) -> None:
        self.j.observe(_snap(app="Code.exe", title="main.py"), now=1000.0)
        self.assertEqual(
            self.j.observe(_snap(app="KeePassXC.exe", title="KeePassXC — Vault"), now=1005.0),
            "private",
        )
        self.j.flush(now=1020.0)
        rows = self.j.recent()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["app"], "Code.exe")
        self.assertEqual(rows[0]["seconds"], 5.0)
        con = sqlite3.connect(str(self.path))
        try:
            dump = " ".join(str(v) for row in con.execute("SELECT app, title FROM spans")
                            for v in row).casefold()
        finally:
            con.close()
        self.assertNotIn("keepass", dump)
        self.assertNotIn("vault", dump)

    def test_a_private_window_alone_never_creates_the_database(self) -> None:
        out = self.j.observe(_snap(app="chrome.exe", title="Chase — Online Banking"), now=1000.0)
        self.assertEqual(out, "private")
        self.assertFalse(self.path.exists())
        self.assertEqual(self.j.stats()["spans"], 0)
        self.assertEqual(self.j.recent(), [])

    def test_blacklist_is_rechecked_at_write_time(self) -> None:
        with mock.patch.object(workspace.privacy, "is_private", side_effect=[False, True]):
            self.j.observe(_snap(), now=1000.0)
            self.j.flush(now=1010.0)
        self.assertEqual(self.j.stats()["spans"], 0)

    def test_blacklist_check_error_is_not_a_crash(self) -> None:
        with mock.patch.object(workspace.privacy, "is_private", side_effect=RuntimeError("x")):
            self.assertEqual(self.j.observe(_snap(), now=1000.0), "error")
        self.assertIsInstance(self.j.observe(None, now=1001.0), str)
        self.assertIsInstance(self.j.observe("junk", now=1002.0), str)

    def test_flush_with_nothing_open_is_harmless(self) -> None:
        self.j.flush(now=1000.0)
        self.j.flush(now=1010.0)
        self.assertEqual(self.j.stats()["spans"], 0)


class RetentionTests(_JournalCase):
    def _insert(self, app, title, start, end, seconds=None):
        self.j._insert(app, title, start, end, (end - start) if seconds is None else seconds)

    def test_prune_removes_spans_older_than_retention(self) -> None:
        now = 10_000_000.0
        self._insert("Code.exe", "old.py", now - 40 * 86400, now - 40 * 86400 + 60)
        self._insert("Code.exe", "recent.py", now - 10, now + 50)
        self.assertEqual(self.j.prune(now=now), 1)
        rows = self.j.recent()
        self.assertEqual([r["title"] for r in rows], ["recent.py"])

    def test_prune_keeps_the_newest_spans_under_the_cap(self) -> None:
        now = 10_000_000.0
        for i in range(4):
            self._insert("Code.exe", f"f{i}.py", now - 100 + i, now - 90 + i)
        with mock.patch.object(workspace, "MAX_SPANS", 2):
            self.assertEqual(self.j.prune(now=now), 2)
        titles = {r["title"] for r in self.j.recent()}
        self.assertEqual(titles, {"f2.py", "f3.py"})

    def test_reads_on_a_missing_database_do_not_create_it(self) -> None:
        self.assertFalse(self.path.exists())
        self.assertEqual(self.j.summary_since(0.0), [])
        self.assertEqual(self.j.recent(), [])
        self.assertEqual(self.j.stats()["spans"], 0)
        self.assertFalse(self.path.exists())


class SummaryTests(_JournalCase):
    def _insert(self, app, title, start, seconds):
        self.j._insert(app, title, start, start + seconds, seconds)

    def test_summary_aggregates_apps_and_top_titles(self) -> None:
        self._insert("Code.exe", "main.py", 1000, 60)
        self._insert("Code.exe", "main.py", 1100, 30)
        self._insert("Code.exe", "notes.md", 1200, 20)
        self._insert("Code.exe", "tiny", 1250, 1)
        self._insert("chrome.exe", "GitHub", 1300, 200)
        self._insert("Code.exe", "old.py", 10, 50)

        rows = self.j.summary_since(900, 2000, top=5)
        self.assertEqual([r["app"] for r in rows], ["chrome.exe", "Code.exe"])
        self.assertEqual(rows[0]["seconds"], 200.0)
        self.assertEqual(rows[0]["titles"], [{"title": "GitHub", "seconds": 200.0}])
        self.assertEqual(rows[1]["seconds"], 111.0)
        self.assertEqual([t["title"] for t in rows[1]["titles"]],
                         ["main.py", "notes.md"])

        only_top = self.j.summary_since(900, 2000, top=1)
        self.assertEqual([r["app"] for r in only_top], ["chrome.exe"])

    def test_summary_window_excludes_spans_outside_it(self) -> None:
        self._insert("Code.exe", "early.py", 100, 50)
        self._insert("Code.exe", "late.py", 5000, 50)
        self.assertEqual(self.j.summary_since(1000, 2000), [])

    def test_recent_is_newest_first_and_stats_totals(self) -> None:
        self._insert("Code.exe", "first.py", 1000, 10)
        self._insert("chrome.exe", "second", 2000, 30)
        rows = self.j.recent(limit=1)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["app"], "chrome.exe")
        st = self.j.stats()
        self.assertEqual(st["spans"], 2)
        self.assertEqual(st["seconds"], 40.0)
        self.assertEqual(st["first"], 1000.0)
        self.assertEqual(st["last"], 2030.0)


class ThreadTests(unittest.TestCase):
    def setUp(self) -> None:
        workspace.stop()
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-workspace-thread-")
        self._old_path = workspace.DB_PATH
        self._old_journal = workspace._journal
        self._old_min = workspace.MIN_SPAN_SECONDS
        self._old_day = workspace._prune_day
        workspace.DB_PATH = Path(self._tmp.name) / "workspace.db"
        workspace._journal = None
        workspace.MIN_SPAN_SECONDS = 0.0
        workspace._prune_day = ""
        self._snap_patch = mock.patch("core.awareness.snapshot", return_value=_snap())
        self._snap_patch.start()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        self._snap_patch.stop()
        workspace.stop()
        workspace.DB_PATH = self._old_path
        workspace._journal = self._old_journal
        workspace.MIN_SPAN_SECONDS = self._old_min
        workspace._prune_day = self._old_day
        self._tmp.cleanup()

    def test_sampler_records_a_span_and_stops_cleanly(self) -> None:
        workspace.start(interval=0.02)
        workspace.start(interval=0.02)   # safe twice
        time.sleep(0.12)
        workspace.stop()
        workspace.stop()                 # safe twice
        st = workspace.stats()
        self.assertGreaterEqual(st["spans"], 1)
        self.assertEqual(st["path"], str(workspace.DB_PATH))

    def test_module_helpers_delegate_to_the_journal(self) -> None:
        self.assertEqual(workspace.observe(_snap(title="main.py"), now=1000.0), "open")
        workspace.flush(now=1010.0)
        self.assertEqual(workspace.stats()["spans"], 1)
        self.assertEqual(workspace.recent()[0]["title"], "main.py")
        self.assertEqual(len(workspace.summary_since(900, 2000)), 1)
        self.assertEqual(workspace.prune(now=1010.0), 0)


if __name__ == "__main__":
    unittest.main()
