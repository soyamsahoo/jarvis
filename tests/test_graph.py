"""memory/graph.py — the temporal knowledge graph in SQLite.

Pinned here: facts keep validity intervals (contradictions close the old fact,
never delete it), as-of queries answer "what was true then", multi-valued
predicates are additive, forgetting is soft by default, every read is safe on a
missing database without creating one, and injection-shaped search text stays
parameterised.
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from memory import graph


class _GraphCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-graph-")
        self._old_path = graph.DB_PATH
        graph.DB_PATH = Path(self._tmp.name) / "knowledge.db"
        graph._WAL_READY.clear()
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        graph.DB_PATH = self._old_path
        graph._WAL_READY.clear()
        self._tmp.cleanup()


class EmptyDatabaseTests(_GraphCase):
    def test_reads_return_empty_and_never_create_the_file(self) -> None:
        self.assertFalse(graph.DB_PATH.exists())
        self.assertEqual(graph.query(), [])
        self.assertEqual(graph.about("User"), [])
        self.assertEqual(graph.timeline("User"), [])
        self.assertEqual(graph.search("anything"), [])
        self.assertEqual(graph.recent_facts(), [])
        self.assertEqual(graph.format_for_prompt(), "")
        self.assertIsNone(graph.get_meta("missing"))
        st = graph.stats()
        self.assertEqual((st["entities"], st["facts"], st["current"]), (0, 0, 0))
        self.assertFalse(graph.DB_PATH.exists())

    def test_meta_roundtrip_after_a_write(self) -> None:
        graph.set_meta("cursor", 42)
        self.assertEqual(graph.get_meta("cursor"), "42")
        self.assertEqual(graph.get_meta("missing", "fallback"), "fallback")


class RememberTests(_GraphCase):
    def test_remember_stores_fact_with_provenance(self) -> None:
        row = graph.remember("User", "lives_in", "Istanbul", confidence=0.9,
                             source="conversation", evidence="I live in Istanbul",
                             valid_from=1000.0)
        self.assertTrue(row["created"])
        self.assertEqual(row["subject"], "User")
        self.assertEqual(row["predicate"], "lives_in")
        self.assertEqual(row["object"], "Istanbul")
        self.assertEqual(row["object_type"], "entity")
        self.assertTrue(row["current"])
        self.assertEqual(row["valid_from"], 1000.0)
        self.assertIsNone(row["valid_to"])
        self.assertEqual(row["source"], "conversation")
        self.assertEqual(row["evidence"], "I live in Istanbul")
        self.assertAlmostEqual(row["confidence"], 0.9)
        self.assertEqual(row["closed"], [])

    def test_value_objects_are_literals_not_entities(self) -> None:
        row = graph.remember("Project Atlas", "deadline", "2026-01-15",
                             object_type="value", valid_from=10.0)
        self.assertEqual(row["object_type"], "value")
        self.assertEqual(row["object"], "2026-01-15")
        row2 = graph.remember("Project Atlas", "deadline", "2026-01-15",
                              object_type="text", valid_from=11.0)
        self.assertFalse(row2["created"])
        self.assertEqual(row2["id"], row["id"])

    def test_repeating_the_same_open_fact_does_not_duplicate(self) -> None:
        first = graph.remember("User", "works_on", "Project Atlas", evidence="")
        second = graph.remember("User", "works_on", "Project Atlas",
                                confidence=0.95, evidence="we are building Atlas")
        self.assertFalse(second["created"])
        self.assertEqual(second["id"], first["id"])
        self.assertEqual(len(graph.query(subject="User", predicate="works_on")), 1)
        stored = graph.query(subject="User", predicate="works_on")[0]
        self.assertAlmostEqual(stored["confidence"], 0.95)
        self.assertIn("Atlas", stored["evidence"])

        third = graph.remember("User", "works_on", "Project Atlas", confidence=0.1)
        self.assertFalse(third["created"])
        self.assertAlmostEqual(graph.query(subject="User", predicate="works_on")[0]["confidence"],
                               0.95)

    def test_entities_are_case_insensitive_and_trimmed(self) -> None:
        a = graph.remember("  User ", "knows", "  Ayse  ", valid_from=5.0)
        b = graph.remember("USER", "knows", "ayse", valid_from=6.0)
        self.assertFalse(b["created"])
        self.assertEqual(a["id"], b["id"])
        self.assertEqual(graph.about("Ayse")[0]["subject"], "User")

    def test_missing_parts_raise_value_error(self) -> None:
        for args in (("", "likes", "tea"), ("User", "", "tea"),
                     ("User", "likes", "   ")):
            with self.subTest(args=args), self.assertRaises(ValueError):
                graph.remember(*args)


class TemporalTests(_GraphCase):
    def test_functional_predicate_supersedes_and_closes_the_old_fact(self) -> None:
        old = graph.remember("User", "lives_in", "Istanbul", valid_from=100.0,
                             evidence="I live in Istanbul")
        new = graph.remember("User", "lives_in", "Paris", valid_from=200.0,
                             evidence="I moved to Paris")
        self.assertTrue(new["created"])
        self.assertEqual(new["closed"], [old["id"]])

        current = graph.query(subject="User", predicate="lives_in", current=True)
        self.assertEqual([r["object"] for r in current], ["Paris"])

        # The old fact is closed, not deleted, and points at its replacement.
        history = graph.query(subject="User", predicate="lives_in", current=False)
        self.assertEqual(len(history), 2)
        closed = [r for r in history if not r["current"]][0]
        self.assertEqual(closed["object"], "Istanbul")
        self.assertEqual(closed["valid_to"], 200.0)
        self.assertEqual(closed["superseded_by"], new["id"])

    def test_as_of_answers_what_was_true_then(self) -> None:
        graph.remember("User", "lives_in", "Istanbul", valid_from=100.0)
        graph.remember("User", "lives_in", "Paris", valid_from=200.0)
        self.assertEqual([r["object"] for r in graph.query(subject="User", as_of=150.0)],
                         ["Istanbul"])
        self.assertEqual([r["object"] for r in graph.query(subject="User", as_of=250.0)],
                         ["Paris"])
        self.assertEqual(graph.query(subject="User", as_of=50.0), [])

    def test_multi_valued_predicates_stay_additive(self) -> None:
        graph.remember("User", "likes", "tea", valid_from=10.0)
        graph.remember("User", "likes", "coffee", valid_from=20.0)
        objs = {r["object"] for r in graph.query(subject="User", predicate="likes")}
        self.assertEqual(objs, {"tea", "coffee"})

    def test_multi_flag_overrides_the_predicate_default(self) -> None:
        a = graph.remember("User", "favourite_color", "blue", valid_from=10.0, multi=True)
        b = graph.remember("User", "favourite_color", "green", valid_from=20.0, multi=True)
        self.assertEqual(b["closed"], [])
        self.assertEqual(len(graph.query(subject="User", predicate="favourite_color")), 2)
        c = graph.remember("User", "likes", "tea", multi=False, valid_from=30.0)
        d = graph.remember("User", "likes", "coffee", multi=False, valid_from=40.0)
        self.assertEqual(d["closed"], [c["id"]])

    def test_closing_never_precedes_when_the_fact_began(self) -> None:
        graph.remember("User", "status", "busy", valid_from=500.0)
        graph.remember("User", "status", "free", valid_from=400.0)
        closed = [r for r in graph.query(subject="User", predicate="status",
                                         current=False) if not r["current"]][0]
        self.assertEqual(closed["valid_to"], 500.0)

    def test_retract_closes_only_the_named_open_fact(self) -> None:
        graph.remember("User", "likes", "tea", valid_from=10.0)
        graph.remember("User", "likes", "coffee", valid_from=20.0)
        self.assertEqual(graph.retract("User", "likes", "tea", when=50.0), 1)
        left = graph.query(subject="User", predicate="likes")
        self.assertEqual([r["object"] for r in left], ["coffee"])
        self.assertEqual(graph.retract("User", "likes", "tea"), 0)

    def test_retract_without_object_closes_all_open_matches(self) -> None:
        graph.remember("User", "likes", "tea", valid_from=10.0)
        graph.remember("User", "likes", "coffee", valid_from=20.0)
        self.assertEqual(graph.retract("User", "likes", when=30.0), 2)
        self.assertEqual(graph.query(subject="User", predicate="likes"), [])
        self.assertEqual(len(graph.query(subject="User", predicate="likes",
                                         current=False)), 2)

    def test_timeline_is_oldest_first_and_marks_both_sides(self) -> None:
        graph.remember("User", "lives_in", "Istanbul", valid_from=100.0)
        graph.remember("User", "lives_in", "Paris", valid_from=200.0)
        graph.remember("Ayse", "knows", "User", valid_from=150.0)
        rows = graph.timeline("User")
        self.assertEqual([r["valid_from"] for r in rows], [100.0, 150.0, 200.0])
        self.assertEqual(rows[0]["side"], "subject")
        self.assertEqual(rows[1]["side"], "object")
        self.assertFalse(rows[0]["current"])
        self.assertTrue(rows[2]["current"])

    def test_about_includes_both_directions_and_only_current(self) -> None:
        graph.remember("User", "lives_in", "Istanbul", valid_from=100.0)
        graph.remember("User", "lives_in", "Paris", valid_from=200.0)
        graph.remember("Ayse", "knows", "User", valid_from=150.0)
        rows = graph.about("User")
        self.assertEqual({r["predicate"] for r in rows}, {"lives_in", "knows"})
        self.assertTrue(all(r["current"] for r in rows))
        objects = {r["predicate"]: (r["subject"], r["object"]) for r in rows}
        self.assertEqual(objects["lives_in"], ("User", "Paris"))
        self.assertEqual(objects["knows"], ("Ayse", "User"))

    def test_query_order_and_limits(self) -> None:
        graph.remember("User", "likes", "tea", valid_from=300.0)
        graph.remember("User", "likes", "coffee", valid_from=100.0)
        graph.remember("User", "likes", "cocoa", valid_from=200.0)
        by_valid = [r["object"] for r in graph.query(subject="User", limit=2)]
        self.assertEqual(by_valid, ["tea", "cocoa"])
        limited = graph.query(subject="User", limit=1)
        self.assertEqual(len(limited), 1)
        by_recorded = graph.query(subject="User", order="recorded", limit=10)
        self.assertEqual({r["object"] for r in by_recorded}, {"tea", "coffee", "cocoa"})


class ForgetTests(_GraphCase):
    def setUp(self) -> None:
        super().setUp()
        graph.remember("User", "likes", "tea", valid_from=10.0)
        graph.remember("User", "likes", "coffee", valid_from=20.0)
        graph.remember("User", "works_at", "Acme", valid_from=30.0)

    def test_forget_needs_a_filter(self) -> None:
        with self.assertRaises(ValueError):
            graph.forget()

    def test_soft_forget_closes_and_keeps_history(self) -> None:
        self.assertEqual(graph.forget(subject="User", predicate="likes"), 2)
        self.assertEqual(graph.query(subject="User", predicate="likes"), [])
        self.assertEqual(len(graph.query(subject="User", predicate="likes",
                                         current=False)), 2)
        self.assertEqual(len(graph.query(subject="User", predicate="works_at")), 1)
        self.assertEqual(graph.forget(subject="User", predicate="likes"), 0)

    def test_soft_forget_by_object(self) -> None:
        self.assertEqual(graph.forget(obj="tea"), 1)
        objs = {r["object"] for r in graph.query(subject="User", predicate="likes")}
        self.assertEqual(objs, {"coffee"})

    def test_hard_forget_deletes_the_rows(self) -> None:
        total_before = graph.stats()["facts"]
        self.assertEqual(graph.forget(subject="User", predicate="likes", hard=True), 2)
        self.assertEqual(graph.stats()["facts"], total_before - 2)
        self.assertEqual(graph.query(subject="User", predicate="likes",
                                     current=False), [])


class SearchTests(_GraphCase):
    def test_every_token_must_match_somewhere_in_the_fact(self) -> None:
        graph.remember("User", "works_on", "Project Atlas",
                       evidence="we shipped the render engine")
        graph.remember("Ayse", "works_at", "Acme", evidence="she joined in May")
        self.assertEqual(len(graph.search("Atlas")), 1)
        self.assertEqual(len(graph.search("project atlas")), 1)
        self.assertEqual(len(graph.search("Atlas shipped")), 1)
        self.assertEqual(graph.search("Atlas Acme"), [])

    def test_evidence_is_searchable_and_current_only_can_be_lifted(self) -> None:
        graph.remember("User", "lives_in", "Istanbul", evidence="born there")
        graph.remember("User", "lives_in", "Paris", evidence="moved for work")
        self.assertEqual(len(graph.search("Istanbul")), 0)
        rows = graph.search("Istanbul", current_only=False)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["object"], "Istanbul")
        self.assertEqual(len(graph.search("moved")), 1)

    def test_injection_shaped_queries_are_parameterised(self) -> None:
        graph.remember("User", "likes", "tea")
        for query in ("' OR 1=1 --", '" OR "', "tea%'); DROP TABLE facts;--",
                      "NEAR(secret)", "^*("):
            with self.subTest(query=query):
                self.assertIsInstance(graph.search(query), list)
        self.assertEqual(graph.stats()["facts"], 1)

    def test_empty_and_single_character_queries_return_nothing(self) -> None:
        graph.remember("User", "likes", "tea")
        self.assertEqual(graph.search(""), [])
        self.assertEqual(graph.search("a"), [])

    def test_recent_facts_respects_since_and_limit(self) -> None:
        graph.remember("User", "likes", "tea", recorded_at=1000.0)
        graph.remember("User", "likes", "coffee", recorded_at=2000.0)
        graph.remember("User", "likes", "cocoa", recorded_at=3000.0)
        rows = graph.recent_facts(since_ts=1500.0, limit=1)
        self.assertEqual([r["object"] for r in rows], ["cocoa"])
        self.assertEqual(len(graph.recent_facts(since_ts=0.0, limit=10)), 3)


class FormattingTests(_GraphCase):
    def test_format_fact_carries_status_confidence_source_and_evidence(self) -> None:
        row = graph.remember("User", "lives_in", "Istanbul", valid_from=1000.0,
                             confidence=0.9, source="conversation",
                             evidence="I live in Istanbul")
        text = graph.format_fact(row)
        self.assertIn("User · lives_in → Istanbul", text)
        self.assertIn("confidence 0.90", text)
        self.assertIn("source: conversation", text)
        self.assertIn('"I live in Istanbul"', text)
        graph.remember("User", "lives_in", "Paris", valid_from=2000.0)
        closed = [r for r in graph.query(subject="User", predicate="lives_in",
                                         current=False) if not r["current"]][0]
        closed_text = graph.format_fact(closed)
        self.assertIn(" → ", closed_text)
        self.assertNotIn("since", closed_text)

    def test_long_evidence_is_truncated(self) -> None:
        row = graph.remember("User", "likes", "tea", evidence="x" * 400)
        text = graph.format_fact(row)
        self.assertIn("...", text)
        self.assertLess(len(text), 350)

    def test_stats_counts_current_evidenced_and_last_consolidated(self) -> None:
        graph.remember("User", "lives_in", "Istanbul", valid_from=10.0,
                       recorded_at=100.0, evidence="a")
        graph.remember("User", "lives_in", "Paris", valid_from=20.0,
                       recorded_at=200.0)
        graph.set_meta("consolidate_last_run", "12345")
        st = graph.stats()
        self.assertEqual(st["entities"], 3)
        self.assertEqual(st["facts"], 2)
        self.assertEqual(st["current"], 1)
        self.assertEqual(st["with_evidence"], 1)
        self.assertEqual(st["oldest"], 100.0)
        self.assertEqual(st["newest"], 200.0)
        self.assertEqual(st["last_consolidated"], "12345")

    def test_format_for_prompt_groups_current_facts_by_subject(self) -> None:
        graph.remember("User", "lives_in", "Istanbul")
        graph.remember("User", "likes", "tea")
        graph.remember("Ayse", "role", "designer")
        text = graph.format_for_prompt()
        self.assertIn("KNOWLEDGE GRAPH", text)
        self.assertIn("- User: ", text)
        self.assertIn("lives_in = Istanbul", text)
        self.assertIn("likes = tea", text)
        self.assertIn("- Ayse: role = designer", text)
        self.assertEqual(text.count("- User:"), 1)

    def test_format_for_prompt_excludes_closed_facts(self) -> None:
        graph.remember("User", "lives_in", "Istanbul")
        graph.remember("User", "lives_in", "Paris")
        text = graph.format_for_prompt()
        self.assertIn("lives_in = Paris", text)
        self.assertNotIn("Istanbul", text)

    def test_format_for_prompt_respects_the_character_budget(self) -> None:
        for i in range(12):
            graph.remember(f"Subject Number {i}", "relates_to",
                           f"Object With A Rather Long Name {i}")
        text = graph.format_for_prompt(limit_chars=500, max_facts=40)
        self.assertIn("More facts are stored", text)
        self.assertLess(len(text), 1200)
        full = graph.format_for_prompt(limit_chars=40_000, max_facts=40)
        self.assertNotIn("More facts are stored", full)
        self.assertEqual(full.count("\n- "), 12)


if __name__ == "__main__":
    unittest.main()
