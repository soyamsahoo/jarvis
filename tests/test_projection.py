"""memory/projection.py — the human-auditable memory.md / user.md / soul.md.

These are generated views of the graph and the profile. Pinned: they are
written atomically, carry provenance and a generated-file banner, stay
readable with an empty database, and one failing renderer does not stop the
other two files from being refreshed.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from memory import config_manager, graph, memory_manager, projection


class _ProjectionCase(unittest.TestCase):
    NOW = 1_765_824_000.0

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-projection-")
        root = Path(self._tmp.name)
        self._old = {
            "DB_PATH": graph.DB_PATH,
            "OUT_DIR": projection.OUT_DIR,
            "MEMORY_PATH": memory_manager.MEMORY_PATH,
        }
        graph.DB_PATH = root / "knowledge.db"
        projection.OUT_DIR = root / "memory"
        memory_manager.MEMORY_PATH = root / "long_term.json"
        graph._WAL_READY.clear()
        memory_manager._trim_notifier = None
        self._cfg = mock.patch.multiple(
            config_manager,
            get_user_name=mock.Mock(return_value="Tony"),
            get_assistant_name=mock.Mock(return_value="JARVIS"),
        )
        self._cfg.start()
        self.addCleanup(self._restore)
        self.addCleanup(memory_manager.MEMORY_PATH.unlink, missing_ok=True)

    def _restore(self) -> None:
        self._cfg.stop()
        graph.DB_PATH = self._old["DB_PATH"]
        projection.OUT_DIR = self._old["OUT_DIR"]
        memory_manager.MEMORY_PATH = self._old["MEMORY_PATH"]
        graph._WAL_READY.clear()
        self._tmp.cleanup()


class RenderTests(_ProjectionCase):
    def test_memory_md_lists_current_then_closed_facts_with_provenance(self) -> None:
        day = 86_400.0
        graph.remember("User", "lives_in", "Istanbul", valid_from=self.NOW - 100 * day,
                       source="conversation", evidence="I live in Istanbul")
        graph.remember("User", "lives_in", "Paris", valid_from=self.NOW - 10 * day,
                       source="consolidation", evidence="moved to Paris")
        graph.remember("User", "likes", "tea", valid_from=self.NOW - 20 * day)

        text = projection.render_memory(now=self.NOW)
        self.assertTrue(text.startswith("# Memory"))
        self.assertIn(projection.BANNER, text)
        self.assertIn("2 current facts across 4 entities", text)
        self.assertIn("3 facts total in history", text)
        current_part, closed_part = text.split("## Recently changed")
        self.assertIn("lives_in → Paris", current_part)
        self.assertIn("likes → tea", current_part)
        self.assertIn("since ", current_part)
        self.assertNotIn("Istanbul", current_part)
        self.assertIn("Istanbul", closed_part)
        self.assertIn('"I live in Istanbul"', closed_part)
        self.assertRegex(closed_part, r"\d{4}-\d{2}-\d{2} → \d{4}-\d{2}-\d{2}")

    def test_memory_md_with_an_empty_graph_says_so(self) -> None:
        text = projection.render_memory(now=self.NOW)
        self.assertIn("_Nothing recorded yet._", text)
        self.assertIn("_No fact has been superseded or retracted yet._", text)
        self.assertFalse(graph.DB_PATH.exists())

    def test_user_md_combines_profile_and_user_graph_facts(self) -> None:
        memory_manager.update_memory(
            {"preferences": {"favorite_food": {"value": "pizza"}}},
            source="conversation", confidence=0.9,
        )
        graph.remember("User", "lives_in", "Istanbul", valid_from=100.0)
        graph.remember("Tony", "works_on", "Project Atlas", valid_from=110.0)
        graph.remember("Ayse", "knows", "User", valid_from=120.0)

        text = projection.render_user(now=self.NOW)
        self.assertTrue(text.startswith("# User"))
        self.assertIn(projection.BANNER, text)
        self.assertIn("### preferences", text)
        self.assertIn("**favorite_food**: pizza", text)
        self.assertIn("lives_in → Istanbul", text)
        self.assertIn("works_on → Project Atlas", text)
        self.assertNotIn("Ayse", text)

    def test_user_md_with_empty_profile_and_graph(self) -> None:
        text = projection.render_user(now=self.NOW)
        self.assertIn("_The profile is empty._", text)
        self.assertIn("_No facts about the user in the graph yet._", text)

    def test_soul_md_states_name_privacy_counts_and_boundaries(self) -> None:
        from core import privacy
        with mock.patch.object(privacy, "extra_patterns", return_value=("acme portal",)):
            text = projection.render_soul(now=self.NOW)
        self.assertTrue(text.startswith("# Soul of JARVIS"))
        self.assertIn(projection.BANNER, text)
        self.assertIn("Tony's own computer", text)
        self.assertIn(f"{len(privacy.DEFAULT_PATTERNS)} built-in", text)
        self.assertIn("1 the user added", text)
        self.assertIn("What I refuse to observe", text)
        self.assertIn("incognito", text.lower())
        self.assertIn("## Boundaries", text)
        self.assertIn("one-tap approval", text)
        self.assertIn("generated", text.lower())


class WriteAllTests(_ProjectionCase):
    def test_write_all_creates_three_markdown_files(self) -> None:
        graph.remember("User", "likes", "tea")
        result = projection.write_all(now=self.NOW)
        self.assertEqual(result["errors"], [])
        self.assertEqual(set(result["paths"]), {"memory", "user", "soul"})
        for name in ("memory", "user", "soul"):
            path = Path(result["paths"][name])
            self.assertTrue(path.exists(), name)
            self.assertIn(projection.BANNER, path.read_text(encoding="utf-8"))
        self.assertTrue(Path(result["paths"]["memory"]).name == "memory.md")
        self.assertTrue(Path(result["paths"]["user"]).name == "user.md")
        self.assertTrue(Path(result["paths"]["soul"]).name == "soul.md")
        leftovers = list(Path(projection.OUT_DIR).glob("*.tmp"))
        self.assertEqual(leftovers, [])

    def test_rewrite_replaces_content_atomically(self) -> None:
        graph.remember("User", "likes", "tea")
        first = projection.write_all(now=self.NOW)
        first_text = Path(first["paths"]["memory"]).read_text(encoding="utf-8")
        graph.remember("User", "likes", "coffee")
        second = projection.write_all(now=self.NOW + 60)
        second_text = Path(second["paths"]["memory"]).read_text(encoding="utf-8")
        self.assertNotEqual(first_text, second_text)
        self.assertIn("coffee", second_text)
        self.assertIn("coffee", second_text)
        self.assertNotIn("coffee", first_text)

    def test_one_failing_renderer_does_not_block_the_others(self) -> None:
        with mock.patch.object(projection, "render_soul",
                               side_effect=RuntimeError("soul on fire")):
            result = projection.write_all(now=self.NOW)
        self.assertEqual(result["soul"], "")
        self.assertTrue(any("soul" in e and "soul on fire" in e
                            for e in result["errors"]))
        self.assertTrue(Path(result["paths"]["memory"]).exists())
        self.assertTrue(Path(result["paths"]["user"]).exists())
        self.assertFalse((Path(projection.OUT_DIR) / "soul.md").exists())


if __name__ == "__main__":
    unittest.main()
