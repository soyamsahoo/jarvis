"""actions/knowledge.py — the model-facing door to the temporal graph.

Pinned here: every action's wording and validation, that writes refresh the
auditable memory.md/user.md/soul.md, that corrections supersede rather than
delete and that hard forget is opt-in, that consolidate runs off-thread, and
that the handler returns failure sentences instead of raising.
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock

from actions import knowledge
from core import outcome, privacy
from memory import config_manager, consolidate, graph, memory_manager, projection


class _KnowledgeCase(unittest.TestCase):
    TS = datetime(2026, 12, 17, 4, 0).timestamp()

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-knowledge-")
        root = Path(self._tmp.name)
        self._old = {
            "graph": graph.DB_PATH,
            "memory": memory_manager.MEMORY_PATH,
            "proj": projection.OUT_DIR,
        }
        graph.DB_PATH = root / "knowledge.db"
        memory_manager.MEMORY_PATH = root / "long_term.json"
        projection.OUT_DIR = root / "memory"
        graph._WAL_READY.clear()
        self._patches = [
            mock.patch.multiple(
                config_manager,
                get_user_name=mock.Mock(return_value="Tony"),
                get_assistant_name=mock.Mock(return_value="JARVIS"),
            ),
            mock.patch.object(privacy, "extra_patterns", return_value=()),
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
        graph._WAL_READY.clear()
        self._tmp.cleanup()

    def _projections(self):
        return {name: (Path(projection.OUT_DIR) / f"{name}.md").read_text(encoding="utf-8")
                for name in ("memory", "user", "soul")}


class MetadataTests(unittest.TestCase):
    def test_tool_metadata(self) -> None:
        self.assertEqual(knowledge.TOOL["name"], "knowledge")
        self.assertEqual(knowledge.TOOL["tier"], "core")
        self.assertIs(knowledge.TOOL["handler"], knowledge.knowledge)
        params = knowledge.TOOL["parameters"]
        self.assertEqual(params["required"], ["action"])
        actions = params["properties"]["action"]["enum"]
        for name in ("search", "about", "remember", "correct", "forget",
                     "timeline", "stats", "consolidate"):
            self.assertIn(name, actions)


class SearchTests(_KnowledgeCase):
    def test_empty_graph_says_so(self) -> None:
        self.assertIn("Nothing in the knowledge graph matches", knowledge.knowledge({"action": "search"}))
        self.assertIn("Nothing in the knowledge graph matches",
                      knowledge.knowledge({"action": "search", "query": "Atlas"}))
        self.assertFalse(graph.DB_PATH.exists())

    def test_search_by_query_and_by_filters(self) -> None:
        graph.remember("User", "works_on", "Project Atlas", evidence="we are building Atlas")
        graph.remember("User", "likes", "tea")
        graph.remember("Ayse", "role", "designer")
        out = knowledge.knowledge({"action": "search", "query": "Atlas"})
        self.assertIn("1 fact(s) matching 'Atlas'", out)
        self.assertIn("User · works_on → Project Atlas", out)

        out = knowledge.knowledge({"action": "search", "subject": "User", "predicate": "likes"})
        self.assertIn("1 current fact(s)", out)
        self.assertIn("likes → tea", out)
        self.assertNotIn("Atlas", out)

        recent = knowledge.knowledge({"action": "search", "limit": 2})
        self.assertIn("most recent current fact(s)", recent)
        self.assertEqual(recent.count("confidence "), 2)

    def test_search_aliases_and_default_action(self) -> None:
        graph.remember("User", "likes", "tea")
        for action in ("recall", "find", "list"):
            self.assertIn("likes → tea", knowledge.knowledge({"action": action}))
        self.assertIn("likes → tea", knowledge.knowledge({"subject": "User"}))

    def test_about(self) -> None:
        self.assertIn("Tell me which", knowledge.knowledge({"action": "about"}))
        graph.remember("User", "likes", "tea")
        out = knowledge.knowledge({"action": "about", "subject": "User"})
        self.assertIn("likes → tea", out)
        self.assertNotIn("lives_in", out)
        self.assertIn("likes → tea", knowledge.knowledge({"action": "about", "subject": "User"}))
        self.assertIn("no current facts about 'Nobody'",
                      knowledge.knowledge({"action": "about", "subject": "Nobody"}))
        self.assertIn("likes → tea", knowledge.knowledge({"action": "entity", "query": "User"}))


class RememberTests(_KnowledgeCase):
    def test_missing_parts_refused(self) -> None:
        for params in ({}, {"subject": "User"}, {"subject": "User", "predicate": "likes"},
                       {"subject": "", "predicate": "likes", "object": "tea"}):
            with self.subTest(params=params):
                out = knowledge.knowledge({"action": "remember", **params})
                self.assertIn("needs a subject, a predicate and an object", out)
        self.assertEqual(graph.stats()["facts"], 0)

    def test_remember_writes_fact_and_refreshes_projections(self) -> None:
        out = knowledge.knowledge({
            "action": "remember", "subject": "User", "predicate": "lives_in",
            "object": "Istanbul", "confidence": 0.8, "evidence": "I live in Istanbul",
        })
        self.assertIn("Noted in the knowledge graph: User · lives_in → Istanbul.", out)
        rows = graph.query(subject="User", predicate="lives_in")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "conversation")
        self.assertAlmostEqual(rows[0]["confidence"], 0.8)
        self.assertEqual(rows[0]["evidence"], "I live in Istanbul")
        self.assertEqual(rows[0]["object_type"], "entity")
        proj = self._projections()
        self.assertIn("lives_in → Istanbul", proj["memory"])
        self.assertIn("lives_in → Istanbul", proj["user"])

    def test_repeat_says_already_known(self) -> None:
        knowledge.knowledge({"action": "remember", "subject": "User",
                             "predicate": "lives_in", "object": "Istanbul"})
        out = knowledge.knowledge({"action": "remember", "subject": "User",
                                   "predicate": "lives_in", "object": "Istanbul"})
        self.assertIn("(already known)", out)
        self.assertEqual(graph.stats()["facts"], 1)

    def test_new_value_closes_old_and_says_so(self) -> None:
        knowledge.knowledge({"action": "remember", "subject": "User",
                             "predicate": "lives_in", "object": "Istanbul"})
        out = knowledge.knowledge({"action": "remember", "subject": "User",
                                   "predicate": "lives_in", "object": "Paris"})
        self.assertIn("closed 1 earlier value", out)
        self.assertNotIn("values", out)
        curls = {r["object"] for r in graph.query(subject="User", predicate="lives_in")}
        self.assertEqual(curls, {"Paris"})
        self.assertEqual(len(graph.query(subject="User", predicate="lives_in", current=False)), 2)
        proj = self._projections()["memory"]
        self.assertIn("lives_in → Paris", proj)
        self.assertIn("1 current facts across 3 entities", proj)
        self.assertIn("2 facts total in history", proj)
        self.assertIn("Istanbul", proj)   # closed history is kept

    def test_literal_flag_marks_value_object_type(self) -> None:
        knowledge.knowledge({"action": "remember", "subject": "Project Atlas",
                             "predicate": "deadline", "object": "2026-01-15",
                             "literal": True})
        row = graph.query(subject="Project Atlas", predicate="deadline")[0]
        self.assertEqual(row["object_type"], "value")
        self.assertEqual(row["confidence"], 0.85)


class CorrectTests(_KnowledgeCase):
    def test_missing_parts_refused(self) -> None:
        self.assertIn("needs the subject and the predicate",
                      knowledge.knowledge({"action": "correct", "subject": "User"}))
        self.assertIn("needs the subject and the predicate",
                      knowledge.knowledge({"action": "correct", "predicate": "lives_in"}))

    def test_correction_with_new_value_supersedes_and_mentions_old(self) -> None:
        knowledge.knowledge({"action": "remember", "subject": "User",
                             "predicate": "lives_in", "object": "Istambul"})
        out = knowledge.knowledge({"action": "correct", "subject": "User",
                                   "predicate": "lives_in", "object": "Istanbul",
                                   "evidence": "spelling"})
        self.assertIn("Corrected: User · lives_in is now Istanbul.", out)
        self.assertIn("(was Istambul)", out)
        row = graph.query(subject="User", predicate="lives_in")[0]
        self.assertEqual(row["source"], "correction")
        self.assertAlmostEqual(row["confidence"], 0.95)
        self.assertEqual(row["evidence"], "spelling")
        closed = [r for r in graph.query(subject="User", predicate="lives_in", current=False)
                  if not r["current"]]
        self.assertEqual(closed[0]["object"], "Istambul")

    def test_first_correction_defaults_to_entity_and_literal_override(self) -> None:
        knowledge.knowledge({"action": "correct", "subject": "User",
                             "predicate": "likes", "object": "tea"})
        self.assertEqual(graph.query(subject="User", predicate="likes")[0]["object_type"], "entity")
        knowledge.knowledge({"action": "correct", "subject": "Project Atlas",
                             "predicate": "deadline", "object": "2026-02-01", "literal": True})
        self.assertEqual(graph.query(subject="Project Atlas", predicate="deadline")[0]["object_type"], "value")

    def test_correction_without_object_retracts(self) -> None:
        knowledge.knowledge({"action": "remember", "subject": "User",
                             "predicate": "likes", "object": "coffee"})
        out = knowledge.knowledge({"action": "correct", "subject": "User", "predicate": "likes"})
        self.assertIn("Marked User · likes as no longer true.", out)
        self.assertEqual(graph.query(subject="User", predicate="likes"), [])
        out = knowledge.knowledge({"action": "correct", "subject": "User", "predicate": "likes"})
        self.assertIn("no current User · likes fact to retract", out)

    def test_correction_without_old_value_has_no_was_clause(self) -> None:
        out = knowledge.knowledge({"action": "correct", "subject": "User",
                                   "predicate": "likes", "object": "tea"})
        self.assertIn("Corrected: User · likes is now tea.", out)
        self.assertNotIn("(was", out)


class ForgetTests(_KnowledgeCase):
    def test_filter_required(self) -> None:
        self.assertIn("Tell me which subject, predicate or object to forget",
                      knowledge.knowledge({"action": "forget"}))
        self.assertIn("Nothing matched, so nothing was forgotten.",
                      knowledge.knowledge({"action": "forget", "subject": "Nobody"}))

    def test_soft_forget_keeps_history_and_hard_deletes(self) -> None:
        knowledge.knowledge({"action": "remember", "subject": "User",
                             "predicate": "likes", "object": "tea"})
        knowledge.knowledge({"action": "remember", "subject": "User",
                             "predicate": "likes", "object": "coffee"})
        out = knowledge.knowledge({"action": "forget", "subject": "User",
                                   "predicate": "likes", "object": "tea"})
        self.assertEqual(out, "Forgot 1 fact (closed as no longer true; history is kept).")
        self.assertEqual([r["object"] for r in graph.query(subject="User", predicate="likes")],
                         ["coffee"])
        self.assertEqual(len(graph.query(subject="User", predicate="likes", current=False)), 2)
        out = knowledge.knowledge({"action": "forget", "subject": "User",
                                   "predicate": "likes", "object": "coffee", "hard": True})
        self.assertEqual(out, "Forgot 1 fact permanently.")
        self.assertEqual(graph.stats()["facts"], 1)
        self.assertIn("tea", self._projections()["memory"])


class TimelineAndStatsTests(_KnowledgeCase):
    def test_timeline(self) -> None:
        self.assertIn("Tell me which entity's timeline",
                      knowledge.knowledge({"action": "timeline"}))
        self.assertIn("no timeline facts for 'Nobody'",
                      knowledge.knowledge({"action": "timeline", "subject": "Nobody"}))
        graph.remember("User", "lives_in", "Istanbul", valid_from=self.TS - 10 * 86400,
                       source="conversation")
        graph.remember("User", "lives_in", "Paris", valid_from=self.TS - 2 * 86400,
                       source="consolidation")
        out = knowledge.knowledge({"action": "timeline", "query": "User"})
        self.assertIn("Timeline for User:", out)
        self.assertIn("[ended] (conversation)", out)
        self.assertIn("→ now: User · lives_in → Paris (consolidation)", out)
        start = datetime.fromtimestamp(self.TS - 10 * 86400).strftime("%Y-%m-%d")
        self.assertIn(f"{start} → ", out)

    def test_timeline_handles_junk_dates(self) -> None:
        graph.remember("User", "status", "x", valid_from=self.TS)
        with mock.patch.object(graph, "timeline", return_value=[{
            "subject": "User", "predicate": "status", "object": "x",
            "valid_from": "bad", "valid_to": "worse", "current": False,
            "source": None,
        }]):
            out = knowledge.knowledge({"action": "timeline", "subject": "User"})
        self.assertIn("? → ?: User · status → x [ended] (unknown)", out)

    def test_stats_empty_then_populated(self) -> None:
        out = knowledge.knowledge({"action": "stats"})
        self.assertIn("0 current facts across 0 entities", out)
        self.assertIn("Last consolidation: never.", out)
        self.assertFalse(graph.DB_PATH.exists())

        graph.remember("User", "lives_in", "Paris", evidence="I live in Paris")
        graph.set_meta(consolidate.META_LAST_RUN, str(self.TS))
        out = knowledge.knowledge({"action": "stats"})
        self.assertIn("1 current facts across 2 entities", out)
        self.assertIn("1 total including history; 1 with evidence", out)
        self.assertIn(datetime.fromtimestamp(self.TS).strftime("%Y-%m-%d %H:%M"), out)

    def test_stats_reports_unreadable_graph_and_junk_timestamp(self) -> None:
        graph.set_meta(consolidate.META_LAST_RUN, "junk")
        self.assertIn("Last consolidation: junk.", knowledge.knowledge({"action": "stats"}))
        with mock.patch.object(graph, "stats", return_value={"error": "locked"}):
            out = knowledge.knowledge({"action": "stats"})
        self.assertIn("could not be read: locked", out)


class ConsolidateActionTests(_KnowledgeCase):
    def test_consolidate_starts_a_background_thread(self) -> None:
        started = []

        class InlineThread:
            def __init__(self, target=None, daemon=None, name=None):
                started.append((target, daemon, name))

            def start(self):
                started[-1][0]()

        with mock.patch.object(knowledge.threading, "Thread", InlineThread), \
                mock.patch.object(consolidate, "run", return_value={
                    "ok": True, "turns": 2, "facts": 1, "errors": []}) as run:
            out = knowledge.knowledge({"action": "consolidate"})
        run.assert_called_once_with()
        self.assertEqual(started[0][1:], (True, "consolidate-manual"))
        self.assertIn("Started consolidating recent conversation", out)

    def test_worker_exception_is_logged_not_raised(self) -> None:
        class InlineThread:
            def __init__(self, target=None, daemon=None, name=None):
                self.target = target

            def start(self):
                self.target()

        with mock.patch.object(knowledge.threading, "Thread", InlineThread), \
                mock.patch.object(consolidate, "run", side_effect=RuntimeError("model down")):
            out = knowledge.knowledge({"action": "consolidate"})
        self.assertIn("Started consolidating", out)

    def test_thread_creation_failure_is_a_failure_sentence(self) -> None:
        with mock.patch.object(knowledge.threading, "Thread", side_effect=RuntimeError("no threads")):
            out = knowledge.knowledge({"action": "consolidate"})
        self.assertIn("could not start: no threads", out)
        self.assertTrue(outcome.is_problem(out))


class FailureTests(_KnowledgeCase):
    def test_unknown_action_lists_the_options(self) -> None:
        out = knowledge.knowledge({"action": "explode"})
        self.assertIn("Unknown knowledge action", out)
        for name in ("search", "about", "remember", "correct", "forget",
                     "timeline", "stats", "consolidate"):
            self.assertIn(name, out)

    def test_graph_exception_becomes_failure_sentence(self) -> None:
        with mock.patch.object(graph, "search", side_effect=RuntimeError("db locked")):
            out = knowledge.knowledge({"action": "search", "query": "Atlas"})
        self.assertIn("knowledge graph could not be used: db locked", out)
        self.assertTrue(outcome.is_problem(out))

    def test_projection_failure_does_not_fail_the_write(self) -> None:
        with mock.patch.object(projection, "write_all", side_effect=RuntimeError("readonly")):
            out = knowledge.knowledge({"action": "remember", "subject": "User",
                                       "predicate": "likes", "object": "tea"})
        self.assertIn("Noted in the knowledge graph", out)
        self.assertEqual(graph.stats()["facts"], 1)

    def test_non_dict_parameters_are_treated_as_search(self) -> None:
        out = knowledge.knowledge("not a dict")  # type: ignore[arg-type]
        self.assertIn("Nothing in the knowledge graph matches", out)


if __name__ == "__main__":
    unittest.main()
