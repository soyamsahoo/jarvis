"""core/audit.py - the record the ACTIVITY panel and the JSONL log share."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from core import audit


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-audit-")
        self._old_dir = audit._AUDIT_DIR
        audit._AUDIT_DIR = Path(self._tmp.name)
        audit.clear()

    def tearDown(self) -> None:
        audit.clear()
        audit._AUDIT_DIR = self._old_dir
        self._tmp.cleanup()

    def test_record_round_trip_and_recent_is_newest_first(self) -> None:
        first = audit.record("tool", "open_app", "opened", duration_ms=12)
        second = audit.record("tool", "close_app", "closed", duration_ms=3)
        self.assertEqual(second["ts"] >= first["ts"], True)
        recent = audit.recent(2)
        self.assertEqual([e["name"] for e in recent], ["close_app", "open_app"])

    def test_secret_fields_are_redacted_at_every_depth(self) -> None:
        entry = audit.record(
            "tool", "login",
            extra={
                "api_key": "sk-live-should-not-appear",
                "nested": {"Access_Token": "nope", "safe": "yes"},
                "items": [{"password": "hunter2"}, {"path": "C:/x"}],
            },
        )
        self.assertEqual(entry["extra"]["api_key"], "***")
        self.assertEqual(entry["extra"]["nested"]["Access_Token"], "***")
        self.assertEqual(entry["extra"]["nested"]["safe"], "yes")
        self.assertEqual(entry["extra"]["items"][0]["password"], "***")
        self.assertEqual(entry["extra"]["items"][1]["path"], "C:/x")

    def test_long_strings_and_lists_are_bounded(self) -> None:
        entry = audit.record(
            "tool", "search",
            extra={"query": "x" * 500, "hits": list(range(50))},
        )
        self.assertEqual(len(entry["extra"]["query"]), 300)
        self.assertTrue(entry["extra"]["query"].endswith("..."))
        self.assertEqual(len(entry["extra"]["hits"]), 20)

    def test_jsonl_file_is_written_and_redacted(self) -> None:
        audit.record("tool", "demo", "ok", extra={"token": "secret"})
        files = list(Path(self._tmp.name).glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        lines = files[0].read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        data = json.loads(lines[0])
        self.assertEqual(data["name"], "demo")
        self.assertEqual(data["extra"]["token"], "***")
        self.assertNotIn("secret", lines[0])

    def test_tool_wrapper_shortens_result_and_counts_errors(self) -> None:
        entry = audit.tool("do_thing", {"a": 1}, "y" * 400, 5.5, ok=False)
        self.assertEqual(entry["status"], "error")
        self.assertEqual(entry["duration_ms"], 5)
        self.assertEqual(len(entry["detail"]), 300)
        stats = audit.stats()
        self.assertEqual(stats["buffered"], 1)
        self.assertEqual(stats["errors"], 1)

    def test_clear_forgets_memory_but_keeps_the_file(self) -> None:
        audit.record("tool", "demo")
        audit.clear()
        self.assertEqual(audit.recent(5), [])
        self.assertEqual(len(list(Path(self._tmp.name).glob("*.jsonl"))), 1)


if __name__ == "__main__":
    unittest.main()
