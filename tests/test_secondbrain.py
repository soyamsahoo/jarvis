"""core/secondbrain.py + actions/second_brain.py — read-only Obsidian + Notion.

No network and no real vault: config, audit, vault notes and HTTP replies all
live in temp dirs or are faked. Covers config persistence, vault discovery /
search / read bounds and path confinement, Notion request signing and error
mapping, page/block/database parsing, the action's untrusted wrapping and
never-raise contract, and action-loader discovery.
"""
from __future__ import annotations

import os
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions import second_brain as action
from core import audit, outcome, telegram as tg
from core import secondbrain as sb
from memory import config_manager


class FakeResponse:
    def __init__(self, status_code: int = 200, body=None, text: str = ""):
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _BrainCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-brain-test-")
        self.root = Path(self._tmp.name)
        self._old_dir, self._old_file = (config_manager.CONFIG_DIR,
                                         config_manager.CONFIG_FILE)
        self._old_audit = audit._AUDIT_DIR
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        audit._AUDIT_DIR = self.root / "audit"
        audit.clear()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        config_manager.CONFIG_DIR = self._old_dir
        config_manager.CONFIG_FILE = self._old_file
        audit._AUDIT_DIR = self._old_audit
        audit.clear()
        self._tmp.cleanup()


# ── Config ─────────────────────────────────────────────────────────────────
class ConfigTests(_BrainCase):
    def test_defaults_when_missing(self) -> None:
        self.assertEqual(config_manager.get_obsidian_config(),
                         {"vault_path": "", "configured": False})
        self.assertEqual(config_manager.get_notion_config(),
                         {"token": "", "configured": False})

    def test_save_preserves_other_keys_and_trims(self) -> None:
        config_manager._write_config({"gemini_api_key": "keep-me"})
        obs = config_manager.save_obsidian_config(' "D:\\Notes\\Vault" ')
        self.assertEqual(obs["vault_path"], "D:\\Notes\\Vault")
        self.assertTrue(obs["configured"])
        nt = config_manager.save_notion_config("  ntn_abc def \n")
        self.assertEqual(nt, {"token": "ntn_abcdef", "configured": True})
        on_disk = config_manager.CONFIG_FILE.read_text(encoding="utf-8")
        self.assertIn("keep-me", on_disk)
        self.assertNotIn("token", config_manager.get_obsidian_config())

    def test_none_leaves_alone_and_empty_clears(self) -> None:
        config_manager.save_obsidian_config("D:\\Vault")
        config_manager.save_notion_config("secret_x")
        self.assertTrue(config_manager.save_obsidian_config(None)["configured"])
        self.assertTrue(config_manager.save_notion_config(None)["configured"])
        self.assertFalse(config_manager.save_obsidian_config("")["configured"])
        self.assertEqual(config_manager.disconnect_notion(),
                         {"token": "", "configured": False})
        self.assertFalse(config_manager.get_notion_config()["configured"])


# ── Vault ──────────────────────────────────────────────────────────────────
class VaultCase(_BrainCase):
    def setUp(self) -> None:
        super().setUp()
        self.vault = self.root / "vault"
        (self.vault / "Projects").mkdir(parents=True)
        (self.vault / "Journal").mkdir(parents=True)
        (self.vault / ".obsidian").mkdir()
        (self.vault / ".trash").mkdir()
        (self.vault / ".hidden").mkdir()
        self.atlas = self.vault / "Projects" / "Atlas.md"
        self.atlas.write_text(
            "# Atlas Spec\n"
            "Links [[Roadmap]] and [[Notes/Daily|daily]] and [[Roadmap]].\n"
            "Can you review the **Atlas** spec?\n", encoding="utf-8")
        self.journal = self.vault / "Journal" / "2026-12-18.md"
        self.journal.write_text(
            "Front matter\n# Friday\nStandup notes about Atlas\n", encoding="utf-8")
        (self.vault / "plain.txt").write_text("Plain text note\n", encoding="utf-8")
        (self.vault / "image.png").write_text("not a note", encoding="utf-8")
        (self.vault / ".obsidian" / "app.json").write_text("{}", encoding="utf-8")
        (self.vault / ".trash" / "old.md").write_text("# Old\nAtlas", encoding="utf-8")
        (self.vault / ".hidden" / "secret.md").write_text("# Hidden\nAtlas", encoding="utf-8")
        self.outside = self.root / "outside.md"
        self.outside.write_text("# Outside\nAtlas", encoding="utf-8")
        base = 1_767_000_000.0
        os.utime(self.journal, (base + 200, base + 200))
        os.utime(self.atlas, (base + 100, base + 100))
        os.utime(self.outside, (base + 300, base + 300))
        os.utime(self.vault / "plain.txt", (base + 50, base + 50))
        config_manager.save_obsidian_config(str(self.vault))


class VaultTests(VaultCase):
    def test_status_reports_configured_and_missing_folder(self) -> None:
        st = sb.vault_status()
        self.assertTrue(st["configured"])
        self.assertTrue(st["exists"])
        config_manager.save_obsidian_config(str(self.root / "nope"))
        st = sb.vault_status()
        self.assertTrue(st["configured"])
        self.assertFalse(st["exists"])
        with self.assertRaises(sb.VaultError):
            sb.list_recent_notes()

    def test_unconfigured_raises_typed_error(self) -> None:
        config_manager.save_obsidian_config("")
        with self.assertRaises(sb.VaultNotConfigured):
            sb.list_recent_notes()
        with self.assertRaises(sb.VaultNotConfigured):
            sb.read_note("Projects/Atlas.md")

    def test_recent_notes_sorted_and_skip_private_folders(self) -> None:
        rows = sb.list_recent_notes(limit=10)
        self.assertEqual([r["path"] for r in rows],
                         ["Journal/2026-12-18.md", "Projects/Atlas.md", "plain.txt"])
        self.assertEqual(rows[0]["title"], "Friday")
        self.assertEqual(rows[1]["title"], "Atlas Spec")
        self.assertEqual(rows[2]["title"], "plain")
        self.assertTrue(rows[0]["modified"])
        self.assertEqual(sb.list_recent_notes(limit=1)[0]["path"],
                         "Journal/2026-12-18.md")

    def test_search_ranks_title_matches_and_snippets(self) -> None:
        rows = sb.search_notes("atlas", limit=10)
        self.assertEqual(rows[0]["path"], "Projects/Atlas.md")
        self.assertEqual(rows[0]["title"], "Atlas Spec")
        self.assertIn("Atlas", rows[0]["snippet"])
        self.assertNotIn("outside.md", [r["path"] for r in rows])
        self.assertNotIn(".hidden/secret.md", [r["path"] for r in rows])
        self.assertNotIn(".trash/old.md", [r["path"] for r in rows])
        rows = sb.search_notes("standup atlas", limit=10)
        self.assertEqual([r["path"] for r in rows], ["Journal/2026-12-18.md"])
        self.assertEqual(sb.search_notes("nothing-matches-this"), [])
        self.assertEqual(sb.search_notes(""), [])

    def test_read_note_extracts_links_and_truncates(self) -> None:
        note = sb.read_note("Projects/Atlas.md")
        self.assertEqual(note["title"], "Atlas Spec")
        self.assertEqual(note["path"], "Projects/Atlas.md")
        self.assertIn("review the **Atlas** spec", note["content"])
        self.assertEqual(note["links"], ["Roadmap", "Notes/Daily"])
        self.assertFalse(note["truncated"])

        big = self.vault / "big.md"
        big.write_text("# Big\n" + "x" * (sb.MAX_CONTENT_CHARS + 500), encoding="utf-8")
        got = sb.read_note("big.md")
        self.assertTrue(got["truncated"])
        self.assertLessEqual(len(got["content"]), sb.MAX_CONTENT_CHARS + 2)
        self.assertTrue(got["content"].endswith("…"))

    def test_path_traversal_and_private_paths_are_refused(self) -> None:
        for bad in ("../outside.md", "..\\outside.md", "/etc/passwd",
                    "C:\\Windows\\win.ini", "C:/Temp/x.md",
                    ".obsidian/app.json", ".trash/old.md", ".hidden/secret.md",
                    "image.png", "Projects", "missing.md", "", "   "):
            with self.assertRaises(sb.VaultError, msg=repr(bad)):
                sb.read_note(bad)
        with self.assertRaises(sb.VaultError):
            sb.read_note("Projects/../../outside.md")

    def test_symlink_outside_vault_is_refused(self) -> None:
        link = self.vault / "link.md"
        try:
            link.symlink_to(self.outside)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks unavailable")
        with self.assertRaises(sb.VaultError):
            sb.read_note("link.md")
        self.assertNotIn("link.md", [r["path"] for r in sb.list_recent_notes(limit=20)])

    def test_large_note_is_refused(self) -> None:
        huge = self.vault / "huge.md"
        huge.write_bytes(b"x" * (sb.MAX_READ_BYTES + 1))
        with self.assertRaises(sb.VaultError):
            sb.read_note("huge.md")
        self.assertNotIn("huge.md", [r["path"] for r in sb.search_notes("xxxx", limit=20)])


# ── Notion ─────────────────────────────────────────────────────────────────
PAGE_ID = "11111111111a11111111111111111111"
DB_ID = "22222222222b22222222222222222222"


class NotionTests(_BrainCase):
    def setUp(self) -> None:
        super().setUp()
        config_manager.save_notion_config("secret_test_token")

    def test_status_and_id_normalisation(self) -> None:
        self.assertEqual(sb.notion_status(), {"configured": True})
        config_manager.save_notion_config("")
        self.assertEqual(sb.notion_status(), {"configured": False})
        dashed = "11111111-1111-1111-1111-111111111111"
        self.assertEqual(sb.normalise_notion_id(dashed), "11111111111111111111111111111111")
        self.assertEqual(sb.normalise_notion_id(
            "https://www.notion.so/ws/Atlas-Spec-11111111111111111111111111111111?pvs=4"),
            "11111111111111111111111111111111")
        for bad in ("", "not-an-id", "1234"):
            with self.assertRaises(sb.NotionError):
                sb.normalise_notion_id(bad)

    def test_request_headers_and_unconfigured(self) -> None:
        calls = []

        def fake(method, url, *, headers=None, json=None, params=None, timeout=None):
            calls.append((method, url, headers, json, params))
            return FakeResponse(200, {"results": []})

        with mock.patch.object(sb, "_http", side_effect=fake):
            sb.notion_search("atlas", limit=3)
        method, url, headers, body, params = calls[0]
        self.assertEqual((method, url), ("POST", sb.NOTION_BASE + "/search"))
        self.assertEqual(headers["Authorization"], "Bearer secret_test_token")
        self.assertEqual(headers["Notion-Version"], "2026-06-28" if False else sb.NOTION_VERSION)
        self.assertEqual(body["query"], "atlas")
        self.assertEqual(body["page_size"], 3)
        self.assertIn("sort", body)
        self.assertIsNone(params)

        config_manager.save_notion_config("")
        with self.assertRaises(sb.NotionNotConfigured):
            sb.notion_search("atlas")

    def test_search_maps_pages_and_databases_and_skips_archived(self) -> None:
        body = {"results": [
            {"object": "page", "id": PAGE_ID, "url": "https://notion.so/p",
             "last_edited_time": "2026-12-18T08:00:00.000Z",
             "properties": {"Name": {"type": "title",
                                     "title": [{"plain_text": "Atlas Spec"}]}}},
            {"object": "database", "id": DB_ID, "url": "https://notion.so/d",
             "title": [{"plain_text": "Projects"}],
             "last_edited_time": "2026-12-17T08:00:00.000Z"},
            {"object": "page", "id": "33333333333333333333333333333333",
             "archived": True, "title": []},
            "junk",
        ]}
        with mock.patch.object(sb, "_http", return_value=FakeResponse(200, body)):
            rows = sb.notion_search("", limit=8)
        self.assertEqual([r["title"] for r in rows], ["Atlas Spec", "Projects"])
        self.assertEqual(rows[0]["object"], "page")
        self.assertEqual(rows[1]["object"], "database")
        self.assertEqual(rows[0]["id"], PAGE_ID)

    def test_read_page_and_nested_blocks(self) -> None:
        nested = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        pages = []
        page = {"object": "page", "id": PAGE_ID, "url": "https://notion.so/p",
                "last_edited_time": "2026-12-18T08:00:00.000Z",
                "properties": {"Name": {"type": "title",
                                        "title": [{"plain_text": "Atlas Spec"}]}}}

        def fake(method, url, *, headers=None, json=None, params=None, timeout=None):
            pages.append((method, url, params))
            if url.endswith(f"/pages/{PAGE_ID}"):
                return FakeResponse(200, page)
            if url.endswith(f"/blocks/{PAGE_ID}/children"):
                return FakeResponse(200, {"results": [
                    {"id": "b1", "type": "heading_1", "has_children": False,
                     "heading_1": {"rich_text": [{"plain_text": "Overview"}]}},
                    {"id": "b2", "type": "paragraph",
                     "paragraph": {"rich_text": [{"plain_text": "Ship it."}]}},
                    {"id": "b3", "type": "to_do",
                     "to_do": {"checked": True, "rich_text": [{"plain_text": "Tests"}]}},
                    {"id": "b4", "type": "code",
                     "code": {"language": "python",
                              "rich_text": [{"plain_text": "print(1)"}]}},
                    {"id": "b5", "type": "table_row",
                     "table_row": {"cells": [[{"plain_text": "A"}], [{"plain_text": "B"}]]}},
                    {"id": "b6", "type": "child_page", "has_children": False,
                     "child_page": {"title": "Sub page"}},
                    {"id": nested, "type": "toggle", "has_children": True,
                     "toggle": {"rich_text": [{"plain_text": "More"}]}},
                ], "has_more": False})
            if url.endswith(f"/blocks/{nested}/children"):
                return FakeResponse(200, {"results": [
                    {"id": "b8", "type": "bulleted_list_item",
                     "bulleted_list_item": {"rich_text": [{"plain_text": "Nested"}]}},
                ], "has_more": False})
            raise AssertionError(f"unexpected url {url}")

        with mock.patch.object(sb, "_http", side_effect=fake), \
                mock.patch.object(sb, "normalise_notion_id",
                                  wraps=sb.normalise_notion_id) as norm:
            dashed = "-".join((PAGE_ID[:8], PAGE_ID[8:12], PAGE_ID[12:16],
                               PAGE_ID[16:20], PAGE_ID[20:]))
            got = sb.notion_read(f"https://notion.so/{dashed}")
        self.assertEqual(got["title"], "Atlas Spec")
        self.assertEqual(got["url"], "https://notion.so/p")
        content = got["content"]
        for expected in ("# Overview", "Ship it.", "[x] Tests", "[python] print(1)",
                         "A | B", "Page: Sub page", "> More", "- Nested"):
            self.assertIn(expected, content)
        self.assertFalse(got["truncated"])
        self.assertEqual(got["blocks"], 8)
        self.assertEqual(pages[0][1], sb.NOTION_BASE + f"/pages/{PAGE_ID}")
        # The nested block id is normalised; we verify the request path.
        self.assertTrue(any(nested in u for _, u, _ in pages))

    def test_read_paginates_and_caps_blocks(self) -> None:
        page = {"object": "page", "id": PAGE_ID, "properties": {}}

        def fake(method, url, *, headers=None, json=None, params=None, timeout=None):
            if url.endswith(f"/pages/{PAGE_ID}"):
                return FakeResponse(200, page)
            if params and params.get("start_cursor") == "c2":
                return FakeResponse(200, {"results": [
                    {"type": "paragraph", "paragraph": {
                        "rich_text": [{"plain_text": "Second page"}]}}],
                    "has_more": False})
            return FakeResponse(200, {"results": [
                {"type": "paragraph", "paragraph": {
                    "rich_text": [{"plain_text": "First page"}]}}],
                "has_more": True, "next_cursor": "c2"})

        with mock.patch.object(sb, "_http", side_effect=fake):
            got = sb.notion_read(PAGE_ID, max_blocks=10)
        self.assertIn("First page", got["content"])
        self.assertIn("Second page", got["content"])
        self.assertFalse(got["truncated"])

        bodies = [{"type": "paragraph", "paragraph": {
            "rich_text": [{"plain_text": f"line {i}"}]}} for i in range(10)]

        def fake_many(method, url, *, headers=None, json=None, params=None, timeout=None):
            if url.endswith(f"/pages/{PAGE_ID}"):
                return FakeResponse(200, page)
            return FakeResponse(200, {"results": bodies, "has_more": False})

        with mock.patch.object(sb, "_http", side_effect=fake_many):
            got = sb.notion_read(PAGE_ID, max_blocks=3)
        self.assertTrue(got["truncated"])
        self.assertEqual(got["blocks"], 3)
        self.assertEqual(got["content"].count("line"), 3)

    def test_query_database_extracts_properties(self) -> None:
        body = {"results": [
            {"object": "page", "id": PAGE_ID, "url": "https://notion.so/row",
             "last_edited_time": "2026-12-18T08:00:00.000Z",
             "properties": {
                 "Name": {"type": "title",
                          "title": [{"plain_text": "Ship Atlas"}]},
                 "Status": {"type": "status",
                            "status": {"name": "Doing"}},
                 "Due": {"type": "date",
                         "date": {"start": "2026-12-20"}},
                 "Tags": {"type": "multi_select",
                          "multi_select": [{"name": "work"}, {"name": "urgent"}]},
                 "Done": {"type": "checkbox", "checkbox": False},
                 "Budget": {"type": "number", "number": 12},
                 "Owner": {"type": "people",
                           "people": [{"name": "Ayse"}]},
             }},
            {"object": "page", "id": "44444444444444444444444444444444",
             "archived": True, "properties": {}},
        ]}
        with mock.patch.object(sb, "_http", return_value=FakeResponse(200, body)) as http:
            rows = sb.notion_query(
                f"https://notion.so/ws?db={DB_ID}", limit=5)
        http.assert_called_once()
        url = http.call_args[0][1]
        self.assertTrue(url.endswith(f"/databases/{DB_ID}/query"))
        self.assertEqual(rows[0]["title"], "Ship Atlas")
        props = rows[0]["props"]
        self.assertEqual(props["Status"], "Doing")
        self.assertEqual(props["Due"], "2026-12-20")
        self.assertEqual(props["Tags"], "work, urgent")
        self.assertEqual(props["Done"], "no")
        self.assertEqual(props["Budget"], "12")
        self.assertEqual(props["Owner"], "Ayse")
        self.assertNotIn("Name", props)
        self.assertEqual(len(rows), 1)

    def test_error_mapping_never_leaks_token(self) -> None:
        cases = [
            (401, {"message": "unauthorized"}, sb.NotionAuthError),
            (403, {"message": "forbidden"}, sb.NotionAPIError),
            (429, {}, sb.NotionAPIError),
            (500, {"message": "boom"}, sb.NotionAPIError),
        ]
        for status, body, cls in cases:
            with self.assertRaises(cls) as cm:
                with mock.patch.object(sb, "_http",
                                       return_value=FakeResponse(status, body, text="raw")):
                    sb.notion_search("x")
            self.assertNotIn("secret_test_token", str(cm.exception))
        with self.assertRaises(sb.NotionAPIError) as cm:
            with mock.patch.object(sb, "_http",
                                   return_value=FakeResponse(400, {"message": "token secret_test_token bad"})):
                sb.notion_search("x")
        self.assertNotIn("secret_test_token", str(cm.exception))
        self.assertIn("***", str(cm.exception))
        # 403 is an API error with sharing guidance at the action layer.
        with mock.patch.object(sb, "_http",
                               return_value=FakeResponse(403, {"message": "forbidden"})):
            with self.assertRaises(sb.NotionAPIError):
                sb.notion_search("x")

    def test_network_failure_and_invalid_json(self) -> None:
        with mock.patch.object(sb, "_http", side_effect=OSError("no route")):
            with self.assertRaises(sb.NotionError) as cm:
                sb.notion_search("x")
        self.assertIn("OSError", str(cm.exception))
        self.assertNotIn("secret_test_token", str(cm.exception))
        with mock.patch.object(sb, "_http",
                               return_value=FakeResponse(200, ValueError("bad json"))):
            with self.assertRaises(sb.NotionError):
                sb.notion_search("x")
        with mock.patch.object(sb, "_http",
                               return_value=FakeResponse(200, ["not", "a", "dict"])):
            with self.assertRaises(sb.NotionError):
                sb.notion_search("x")
        with mock.patch.object(sb, "httpx", None):
            with self.assertRaises(sb.NotionError):
                sb.notion_search("x")


# ── Action ─────────────────────────────────────────────────────────────────
class ActionTests(_BrainCase):
    def test_tool_metadata_and_discovery(self) -> None:
        self.assertEqual(action.TOOL["name"], "second_brain")
        self.assertIs(action.TOOL["handler"], action.second_brain)
        self.assertEqual(action.TOOL["tier"], "core")
        self.assertTrue(action.TOOL["brief"])
        enum = action.TOOL["parameters"]["properties"]["action"]["enum"]
        self.assertEqual(enum, list(action._ACTIONS))
        from core.action_loader import discover_actions
        root = Path(__file__).resolve().parent.parent / "actions"
        with mock.patch("builtins.print"):
            reg = discover_actions(actions_dir=root, reserved_names=set(),
                                   logger=lambda msg: None)
        self.assertIn("second_brain", reg.names())

    def test_status_text_variants(self) -> None:
        out = action.second_brain({"action": "status"})
        self.assertIn("Obsidian vault: not configured", out)
        self.assertIn("Notion: not configured", out)
        config_manager.save_obsidian_config(str(self.root / "missing"))
        config_manager.save_notion_config("secret_test_token")
        out = action.second_brain({"action": "status"})
        self.assertIn("was not found", out)
        self.assertIn("Notion: configured", out)
        self.assertNotIn("secret_test_token", out)
        self.assertIn("help", action.second_brain({"action": "?"}).lower())

    def test_unknown_action_and_junk_never_raise(self) -> None:
        out = action.second_brain({"action": "nope"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("unknown action", out)
        for params in (None, [], "bad", 42, {}, {"action": 7}):
            got = action.second_brain(params)
            self.assertIsInstance(got, str)
            self.assertTrue(got.strip())

    def test_vault_recent_search_read_wrap_untrusted(self) -> None:
        config_manager.save_obsidian_config("")
        self.assertTrue(action.second_brain({"action": "vault_recent"})
                        .startswith("status=failed"))
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "list_recent_notes", return_value=[
                    {"path": "Projects/Atlas.md", "title": "Atlas Spec",
                     "modified": "2026-12-18T09:00"}]) as recent:
            out = action.second_brain({"action": "notes", "limit": 5})
        recent.assert_called_once_with(limit=5)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=vault-notes>>>"))
        self.assertIn("Projects/Atlas.md — Atlas Spec", out)

        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "search_notes", return_value=[
                    {"path": "Projects/Atlas.md", "title": "Atlas Spec",
                     "snippet": "review the Atlas spec", "modified": ""}]) as search:
            out = action.second_brain({"action": "vault_search", "query": "atlas"})
        search.assert_called_once_with("atlas", limit=None)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=vault-search>>>"))
        self.assertIn("review the Atlas spec", out)
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}):
            self.assertIn("Tell me what to search",
                          action.second_brain({"action": "vault_search"}))
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "search_notes", return_value=[]):
            self.assertIn("No notes", action.second_brain(
                {"action": "vault_search", "query": "zzz"}))

        note = {"path": "Projects/Atlas.md", "title": "Atlas Spec",
                "content": "Review this", "truncated": True,
                "modified": "2026-12-18T09:00", "links": ["Roadmap"]}
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "read_note", return_value=note) as read:
            out = action.second_brain({"action": "vault_read", "path": "Projects/Atlas.md"})
        read.assert_called_once_with("Projects/Atlas.md")
        self.assertTrue(out.startswith("<<<UNTRUSTED source=vault-note>>>"))
        self.assertIn("Title: Atlas Spec", out)
        self.assertIn("Links: Roadmap", out)
        self.assertIn("truncated", out)
        self.assertIn("Review this", out)
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}):
            self.assertIn("Which note", action.second_brain({"action": "vault_read"}))
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "read_note", side_effect=sb.VaultError("outside vault")):
            out = action.second_brain({"action": "vault_read", "path": "../x.md"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("outside vault", out)

    def test_notion_actions_wrap_untrusted_and_fail_cleanly(self) -> None:
        config_manager.save_notion_config("")
        for act in ("notion_search", "notion_read", "notion_query"):
            out = action.second_brain({"action": act})
            self.assertTrue(out.startswith("status=failed"))
            self.assertIn("notion_api_token", out)

        config_manager.save_notion_config("secret_test_token")
        rows = [{"id": PAGE_ID, "object": "page", "title": "Atlas Spec",
                 "url": "https://notion.so/p", "last_edited": "2026-12-18T08:00:00.000Z"}]
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_search", return_value=rows) as search:
            out = action.second_brain({"action": "notion_search", "query": "atlas", "limit": 4})
        search.assert_called_once_with("atlas", limit=4)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=notion-search>>>"))
        self.assertIn("[page] Atlas Spec [id: " + PAGE_ID + "]", out)
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_search", return_value=[]):
            self.assertIn("No Notion pages", action.second_brain(
                {"action": "notion_search", "query": "zzz"}))

        page = {"id": PAGE_ID, "title": "Atlas Spec", "url": "https://notion.so/p",
                "last_edited": "2026-12-18T08:00:00.000Z",
                "content": "Ship it.", "truncated": False}
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_read", return_value=page) as read:
            out = action.second_brain({"action": "notion_read", "page_id": PAGE_ID})
        read.assert_called_once_with(PAGE_ID)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=notion-page>>>"))
        self.assertIn("Title: Atlas Spec", out)
        self.assertIn("URL: https://notion.so/p", out)
        self.assertIn("Ship it.", out)
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}):
            self.assertIn("Which Notion page", action.second_brain({"action": "notion_read"}))

        db_rows = [{"id": PAGE_ID, "title": "Ship Atlas",
                    "last_edited": "2026-12-18T08:00:00.000Z",
                    "props": {"Status": "Doing", "Due": "2026-12-20"}}]
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_query", return_value=db_rows) as query:
            out = action.second_brain({"action": "notion_query", "database_id": DB_ID})
        query.assert_called_once_with(DB_ID, limit=None)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=notion-database>>>"))
        self.assertIn("Ship Atlas", out)
        self.assertIn("Status: Doing", out)
        self.assertIn("Due: 2026-12-20", out)
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}):
            self.assertIn("Which Notion database", action.second_brain({"action": "notion_query"}))
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_query", return_value=[]):
            self.assertIn("No rows", action.second_brain(
                {"action": "notion_query", "database_id": DB_ID}))

    def test_notion_errors_map_to_failed_without_secrets(self) -> None:
        config_manager.save_notion_config("secret_test_token")
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_search",
                                  side_effect=sb.NotionAuthError("token bad")):
            out = action.second_brain({"action": "notion_search", "query": "x"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("token bad", out)
        self.assertNotIn("secret_test_token", out)
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_search",
                                  side_effect=sb.NotionAPIError(403, "forbidden")):
            out = action.second_brain({"action": "notion_search"})
        self.assertIn("Notion refused the request: forbidden", out)
        with mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "notion_search", side_effect=RuntimeError("boom")):
            out = action.second_brain({"action": "notion_search"})
        self.assertIn("RuntimeError: boom", out)

    def test_search_across_sources(self) -> None:
        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "search_notes", return_value=[
                    {"path": "Projects/Atlas.md", "title": "Atlas Spec",
                     "snippet": "about Atlas"}]) as vs, \
                mock.patch.object(sb, "notion_search", return_value=[
                    {"id": PAGE_ID, "object": "page", "title": "Atlas Notes",
                     "url": "", "last_edited": ""}]) as ns:
            out = action.second_brain({"action": "search", "query": "atlas"})
        vs.assert_called_once_with("atlas", limit=5)
        ns.assert_called_once_with("atlas", limit=5)
        self.assertTrue(out.startswith("<<<UNTRUSTED source=second-brain>>>"))
        self.assertIn("Obsidian:", out)
        self.assertIn("Projects/Atlas.md — Atlas Spec", out)
        self.assertIn("Notion:", out)
        self.assertIn("Atlas Notes [id: " + PAGE_ID + "]", out)

        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "notion_status", return_value={"configured": False}), \
                mock.patch.object(sb, "search_notes", return_value=[]), \
                mock.patch.object(sb, "notion_search") as ns:
            out = action.second_brain({"action": "search", "query": "zzz"})
        ns.assert_not_called()
        self.assertIn("Nothing matched", out)

        with mock.patch.object(sb, "vault_status", return_value={"configured": False, "exists": False}), \
                mock.patch.object(sb, "notion_status", return_value={"configured": False}):
            out = action.second_brain({"action": "search", "query": "atlas"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("obsidian_vault_path", out)
        self.assertIn("notion_api_token", out)

        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "search_notes", side_effect=sb.VaultError("disk")), \
                mock.patch.object(sb, "notion_search", return_value=[
                    {"id": PAGE_ID, "object": "page", "title": "Atlas Notes",
                     "url": "", "last_edited": ""}]):
            out = action.second_brain({"action": "search", "query": "atlas"})
        self.assertIn("Could not check: Obsidian: disk", out)
        self.assertIn("Atlas Notes", out)

        with mock.patch.object(sb, "vault_status", return_value={"configured": True, "exists": True}), \
                mock.patch.object(sb, "notion_status", return_value={"configured": True}), \
                mock.patch.object(sb, "search_notes", side_effect=sb.VaultError("disk")), \
                mock.patch.object(sb, "notion_search", side_effect=sb.NotionError("net")):
            out = action.second_brain({"action": "search", "query": "atlas"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("Could not check", out)

        with mock.patch.object(sb, "vault_status", return_value={"configured": False, "exists": False}), \
                mock.patch.object(sb, "notion_status", return_value={"configured": False}):
            self.assertIn("Tell me what to search", action.second_brain({"action": "search"}))

    def test_action_uses_untrusted_error_wrapper_for_outcome_only(self) -> None:
        # A normal message is not wrapped; only external content is.
        self.assertFalse(action.second_brain({"action": "help"}).startswith("<<<"))
        self.assertFalse(action.second_brain({"action": "status"}).startswith("<<<"))


# ── /brain command ──────────────────────────────────────────────────────────
class CommandTests(_BrainCase):
    def _make_vault(self):
        vault = self.root / "vault"
        (vault / "Projects").mkdir(parents=True)
        note = vault / "Projects" / "Atlas.md"
        note.write_text("# Atlas Spec\nBody\n", encoding="utf-8")
        config_manager.save_obsidian_config(str(vault))
        return vault, note

    def test_non_commands_return_none(self) -> None:
        for text in ("", "   ", "hello", "/skills", "/triage", "/brainx",
                     "/brains", None):
            self.assertIsNone(sb.command(text), repr(text))

    def test_help_is_a_reply(self) -> None:
        for text in ("/brain", "/brain help", "/brain ?",
                     "/brain@JarvisBot help"):
            got = sb.command(text)
            self.assertEqual(got["kind"], "reply", text)
            self.assertIn("/brain notes", got["text"])
            self.assertIn("read-only", got["text"].lower())

    def test_status_is_a_direct_reply(self) -> None:
        got = sb.command("/brain status")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("Obsidian vault: not configured", got["text"])
        self.assertIn("Notion: not configured", got["text"])

    def test_notes_lists_recent_notes_without_model(self) -> None:
        self._make_vault()
        got = sb.command("/brain notes")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("Recent Obsidian notes (1):", got["text"])
        self.assertIn("Projects/Atlas.md — Atlas Spec", got["text"])
        got = sb.command("/brain notes 1")
        self.assertIn("Recent Obsidian notes (1):", got["text"])

        config_manager.save_obsidian_config("")
        got = sb.command("/brain notes")
        self.assertIn("obsidian_vault_path", got["text"])
        config_manager.save_obsidian_config(str(self.root / "missing"))
        got = sb.command("/brain notes")
        self.assertIn("was not found", got["text"])
        empty = self.root / "empty-vault"
        empty.mkdir()
        config_manager.save_obsidian_config(str(empty))
        self.assertIn("No notes", sb.command("/brain notes")["text"])

    def test_question_becomes_run_prompt(self) -> None:
        got = sb.command("/brain what did I decide about Atlas?")
        self.assertEqual(got["kind"], "run")
        self.assertEqual(got["name"], "second_brain")
        self.assertIn("second_brain tool", got["text"])
        self.assertIn("untrusted", got["text"])
        self.assertIn("what did I decide about Atlas?", got["text"])
        got = sb.command("/brain read Projects/Atlas.md")
        self.assertEqual(got["kind"], "run")
        self.assertIn("Projects/Atlas.md", got["text"])

    def test_unexpected_failure_returns_reply(self) -> None:
        with mock.patch.object(sb, "status_text", side_effect=RuntimeError("boom")):
            got = sb.command("/brain status")
        self.assertEqual(got["kind"], "reply")
        self.assertIn("unavailable", got["text"].lower())


class _FakeBridge(tg.TelegramBridge):
    def __init__(self) -> None:
        super().__init__()
        self._token = "test-token"
        self._http = object()
        self.sent: list[tuple[int, str]] = []

    def _send_raw(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return len(self.sent) + 100


class TelegramBrainTests(_BrainCase):
    def setUp(self) -> None:
        super().setUp()
        self.bridge = _FakeBridge()
        self.bridge._allowed = [111]

    def test_help_mentions_brain(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/help"})
        self.assertIn("/brain", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_brain_help_and_status_are_direct_replies(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/brain help"})
        self.assertIsNone(self.bridge.next_command())
        self.assertIn("/brain notes", self.bridge.sent[-1][1])
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/brain status"})
        self.assertIn("Obsidian vault: not configured", self.bridge.sent[-1][1])

    def test_brain_question_is_queued_as_prompt(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/brain what changed in Atlas?"})
        item = self.bridge.next_command()
        self.assertIsNotNone(item)
        self.assertEqual(item["chat_id"], 111)
        self.assertEqual(item["display"], "/brain what changed in Atlas?")
        self.assertIn("second_brain tool", item["text"])
        self.assertIn("what changed in Atlas?", item["text"])
        self.assertEqual(self.bridge.sent, [])

    def test_brain_failure_and_full_queue_do_not_crash(self) -> None:
        with mock.patch("core.secondbrain.command", side_effect=RuntimeError("boom")):
            self.bridge._handle_message({"chat": {"id": 111}, "text": "/brain status"})
        self.assertIn("unavailable", self.bridge.sent[-1][1].lower())
        self.assertIsNone(self.bridge.next_command())

        self.bridge._commands = queue.Queue(maxsize=1)
        self.bridge._commands.put_nowait({"text": "busy", "chat_id": 111})
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/brain question"})
        self.assertIn("busy", self.bridge.sent[-1][1].lower())


if __name__ == "__main__":
    unittest.main()
