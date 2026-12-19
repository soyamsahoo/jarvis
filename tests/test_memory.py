"""memory/memory_manager.py and actions/memory.py - provenance and correction."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from memory import memory_manager as memory


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-memory-")
        self._old_path = memory.MEMORY_PATH
        memory.MEMORY_PATH = Path(self._tmp.name) / "long_term.json"
        memory._trim_notifier = None
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        memory.MEMORY_PATH = self._old_path
        self._tmp.cleanup()

    def _stored(self) -> dict:
        return json.loads(memory.MEMORY_PATH.read_text(encoding="utf-8"))

    def test_new_fact_has_source_confidence_and_dates(self) -> None:
        memory.update_memory(
            {"preferences": {"favorite_food": {"value": "pizza"}}},
            source="conversation", confidence=0.9)
        entry = self._stored()["preferences"]["favorite_food"]
        self.assertEqual(entry["value"], "pizza")
        self.assertEqual(entry["source"], "conversation")
        self.assertAlmostEqual(entry["confidence"], 0.9)
        self.assertTrue(entry["created"])
        self.assertTrue(entry["updated"])

    def test_correction_keeps_the_previous_value(self) -> None:
        memory.remember("favorite_food", "pizza", category="preferences")
        result = memory.correct("favorite_food", "pasta", category="preferences",
                                reason="changed their mind")
        self.assertIn("Corrected", result)
        entry = self._stored()["preferences"]["favorite_food"]
        self.assertEqual(entry["value"], "pasta")
        self.assertEqual(entry["source"], "correction")
        self.assertEqual(entry["history"][-1]["value"], "pizza")
        self.assertEqual(entry["reason"], "changed their mind")

    def test_explain_returns_the_source_and_the_old_value(self) -> None:
        memory.remember("favorite_food", "pizza", category="preferences")
        memory.correct("favorite_food", "pasta", category="preferences")
        text = memory.explain_memory("favorite_food")
        self.assertIn("source correction", text)
        self.assertIn("pasta", text)
        self.assertIn("before: pizza", text)

    def test_search_includes_provenance(self) -> None:
        memory.remember("favorite_food", "pizza", category="preferences")
        text = memory.search_memory("food")
        self.assertIn("preferences/favorite food: pizza", text)
        self.assertIn("[conversation", text)

    def test_forget_and_ui_rows(self) -> None:
        memory.remember("favorite_food", "pizza", category="preferences")
        rows = memory.all_entries_for_ui()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["source"], "conversation")
        self.assertEqual(rows[0]["confidence"], 1.0)
        self.assertIn("Forgotten", memory.forget("favorite_food", "preferences"))
        self.assertEqual(memory.all_entries_for_ui(), [])

    def test_legacy_bare_string_is_read_and_backfilled(self) -> None:
        memory.MEMORY_PATH.parent.mkdir(parents=True, exist_ok=True)
        memory.MEMORY_PATH.write_text(
            json.dumps({"notes": {"nickname": "Ace"}}), encoding="utf-8")
        rows = memory.all_entries_for_ui()
        self.assertEqual(rows[0]["value"], "Ace")
        self.assertEqual(rows[0]["source"], "legacy")

        # Saving the same value should upgrade the shape without changing it.
        memory.remember("nickname", "Ace")
        entry = self._stored()["notes"]["nickname"]
        self.assertEqual(entry["value"], "Ace")
        self.assertEqual(entry["source"], "conversation")

    def test_confidence_is_clamped(self) -> None:
        memory.update_memory({"notes": {"a": {"value": "x"}}}, confidence=5)
        memory.update_memory({"notes": {"b": {"value": "y"}}}, confidence=-2)
        data = self._stored()["notes"]
        self.assertEqual(data["a"]["confidence"], 1.0)
        self.assertEqual(data["b"]["confidence"], 0.0)

    def test_save_is_atomic_and_leaves_no_temp_file(self) -> None:
        memory.remember("favorite_food", "pizza", category="preferences")
        self.assertFalse((memory.MEMORY_PATH.parent / "long_term.json.tmp").exists())
        self.assertEqual(self._stored()["preferences"]["favorite_food"]["value"], "pizza")

    def test_session_summary_round_trip(self) -> None:
        memory.save_session_summary("Talked about the render.")
        entry = memory.pop_last_session()
        self.assertEqual(entry["summary"], "Talked about the render.")
        self.assertIsNone(memory.pop_last_session())


class MemoryActionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-memory-action-")
        self._old_path = memory.MEMORY_PATH
        memory.MEMORY_PATH = Path(self._tmp.name) / "long_term.json"
        memory._trim_notifier = None
        memory.remember("favorite_food", "pizza", category="preferences")
        from actions import memory as action
        self.action = action
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        memory.MEMORY_PATH = self._old_path
        self._tmp.cleanup()

    def test_correct_without_category_finds_the_unique_key(self) -> None:
        result = self.action.memory_manage({
            "action": "correct", "key": "favorite_food", "value": "pasta",
        })
        self.assertIn("Corrected", result)
        self.assertEqual(memory.all_entries_for_ui()[0]["value"], "pasta")

    def test_forget_and_why_and_list(self) -> None:
        why = self.action.memory_manage({"action": "why", "key": "favorite_food"})
        self.assertIn("source conversation", why)

        listing = self.action.memory_manage({"action": "list", "query": "food"})
        self.assertIn("pizza", listing)

        removed = self.action.memory_manage({
            "action": "forget", "key": "favorite_food",
        })
        self.assertIn("Forgotten", removed)
        self.assertEqual(memory.all_entries_for_ui(), [])

    def test_bad_requests_are_sentences_not_exceptions(self) -> None:
        self.assertIn("needs both", self.action.memory_manage({
            "action": "correct", "key": "x",
        }))
        self.assertIn("Tell me which fact", self.action.memory_manage({
            "action": "forget",
        }))
        self.assertIn("nothing stored", self.action.memory_manage({
            "action": "forget", "key": "nothing_like_this",
        }))
        self.assertIn("Use action", self.action.memory_manage({"action": "bogus"}))

    def test_tool_declaration_is_well_formed(self) -> None:
        tool = self.action.TOOL
        self.assertEqual(tool["name"], "memory_manage")
        self.assertEqual(set(tool["parameters"]["properties"]["action"]["enum"]),
                         {"correct", "forget", "why", "list"})
        self.assertEqual(tool["parameters"]["required"], ["action"])


if __name__ == "__main__":
    unittest.main()
