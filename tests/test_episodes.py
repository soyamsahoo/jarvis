"""memory/episodes.py and actions/history.py - searchable conversation memory."""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from memory import episodes


class EpisodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-episodes-")
        episodes.shutdown()
        self._old_path = episodes.DB_PATH
        self._old_session = episodes._SESSION
        episodes.DB_PATH = Path(self._tmp.name) / "episodes.db"
        episodes._SESSION = ""
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        episodes.shutdown()
        episodes.DB_PATH = self._old_path
        episodes._SESSION = self._old_session
        self._tmp.cleanup()

    def _seed(self) -> None:
        episodes.record("user", "Let's use the Samsung SSD for the render cache.")
        episodes.record("assistant", "Agreed — the Samsung 990 Pro is fast enough.")
        episodes.record("user", "Remind me to call Ayse about the trip.")
        episodes.record("assistant", "I will remind you tomorrow morning.")
        episodes.flush()

    def test_turns_are_written_and_searchable(self) -> None:
        self._seed()
        rows = episodes.search("Samsung")
        self.assertEqual(len(rows), 2)
        self.assertEqual({r["role"] for r in rows}, {"user", "assistant"})
        self.assertTrue(all(r["time"] for r in rows))
        self.assertIn("990 Pro", " ".join(r["text"] for r in rows))

    def test_every_word_must_match(self) -> None:
        self._seed()
        self.assertEqual(len(episodes.search("Samsung render")), 1)
        self.assertEqual(episodes.search("Samsung Ayse"), [])

    def test_prefix_search_finds_the_word(self) -> None:
        self._seed()
        self.assertTrue(episodes.search("rend"))
        self.assertTrue(episodes.search("remind"))

    def test_operators_cannot_be_injected(self) -> None:
        self._seed()
        for query in ('NEAR(secret)', 'foo" OR "bar', "Samsung -render",
                      "^*(", "a AND b"):
            with self.subTest(query=query):
                self.assertIsInstance(episodes.search(query), list)

    def test_recent_is_newest_first_and_limited(self) -> None:
        self._seed()
        rows = episodes.recent(2)
        self.assertEqual(len(rows), 2)
        self.assertGreaterEqual(rows[0]["ts"], rows[1]["ts"])
        self.assertIn("remind", rows[0]["text"].lower())

    def test_days_filter_excludes_old_turns(self) -> None:
        old = time.time() - 10 * 86400
        episodes.record("user", "This is an old decision about the attic.", ts=old)
        episodes.record("user", "This is a new decision about the attic.")
        episodes.flush()
        self.assertEqual(len(episodes.search("attic")), 2)
        self.assertEqual(len(episodes.search("attic", days=2)), 1)

    def test_empty_and_whitespace_turns_are_ignored(self) -> None:
        episodes.record("user", "   ")
        episodes.record("assistant", "")
        episodes.flush()
        self.assertEqual(episodes.stats()["turns"], 0)

    def test_long_turns_are_capped(self) -> None:
        episodes.record("assistant", "x" * 5000)
        episodes.flush()
        rows = episodes.recent(1)
        self.assertEqual(len(rows[0]["text"]), episodes.MAX_TURN_CHARS)

    def test_session_label_is_attached(self) -> None:
        sid = episodes.new_session()
        episodes.record("user", "A turn in a labelled session.")
        episodes.flush()
        con = episodes._connect()
        try:
            stored = con.execute("SELECT session FROM turns").fetchone()[0]
        finally:
            con.close()
        self.assertEqual(stored, sid)

    def test_flush_waits_for_the_writer(self) -> None:
        for i in range(20):
            episodes.record("user", f"turn {i}")
        episodes.flush()
        self.assertEqual(episodes.stats()["turns"], 20)


class HistoryActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-history-")
        episodes.shutdown()
        self._old_path = episodes.DB_PATH
        episodes.DB_PATH = Path(self._tmp.name) / "episodes.db"
        episodes._SESSION = ""
        episodes.record("user", "We chose the blue theme for the dashboard.")
        episodes.record("assistant", "The blue theme is set.")
        episodes.flush()
        from actions import history as action
        self.action = action
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        episodes.shutdown()
        episodes.DB_PATH = self._old_path
        self._tmp.cleanup()

    def test_search_returns_readable_turns(self) -> None:
        text = self.action.recall_history({"query": "blue theme"})
        self.assertIn("Past conversation", text)
        self.assertIn("You:", text)
        self.assertIn("blue theme", text)
        self.assertIn("JARVIS:", text)

    def test_empty_query_returns_recent(self) -> None:
        text = self.action.recall_history({})
        self.assertIn("Most recent conversation", text)

    def test_missing_match_is_a_sentence(self) -> None:
        text = self.action.recall_history({"query": "quantum banana"})
        self.assertIn("found nothing", text)

    def test_bad_values_do_not_raise(self) -> None:
        self.assertIn("Most recent", self.action.recall_history(
            {"query": "", "days": "soon", "limit": "many"}))
        self.assertIsInstance(self.action.recall_history(None), str)

    def test_tool_declaration_is_well_formed(self) -> None:
        tool = self.action.TOOL
        self.assertEqual(tool["name"], "recall_history")
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertIn("query", tool["parameters"]["properties"])
        self.assertEqual(tool["tier"], "core")


if __name__ == "__main__":
    unittest.main()
