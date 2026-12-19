"""core/selfmodel.py + actions/self_status.py + Telegram /self — self-knowledge.

Reads live constants from disk/config; config is pointed at a temp folder so
the tests never touch the real api_keys.json. `/self` and the tool are checked
through the same text renderers the prompt uses.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions import self_status as action
from core import audit, selfmodel
from core import telegram as tg
from memory import config_manager


class _SelfCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-self-test-")
        self.root = Path(self._tmp.name)
        self._old = {
            "cfg_dir": config_manager.CONFIG_DIR,
            "cfg_file": config_manager.CONFIG_FILE,
            "audit": audit._AUDIT_DIR,
            "registered": list(selfmodel._registered),
        }
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        audit._AUDIT_DIR = self.root / "audit"
        audit.clear()
        selfmodel._registered = []
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        selfmodel._registered = self._old["registered"]
        config_manager.CONFIG_DIR = self._old["cfg_dir"]
        config_manager.CONFIG_FILE = self._old["cfg_file"]
        audit._AUDIT_DIR = self._old["audit"]
        audit.clear()
        self._tmp.cleanup()


class SelfModelCatalogTests(_SelfCase):
    def test_live_declarations_are_registered_and_used(self) -> None:
        decls = [
            {"name": "run_command", "description": "Runs an approved command"},
            {"name": "send_message", "description": "Sends a message"},
            {"name": "run_command", "description": "duplicate is dropped"},
        ]
        selfmodel.register(decls)
        snap = selfmodel.snapshot()
        names = [t["name"] for t in snap["tools"]]
        self.assertEqual(names, ["run_command", "send_message"])
        self.assertEqual(snap["tool_count"], 2)
        self.assertIn("run_command", snap["gated"])

    def test_disk_scan_finds_actions_and_plugins(self) -> None:
        tools = selfmodel._catalog()
        names = {t["name"] for t in tools}
        self.assertIn("run_command", names)
        self.assertIn("self_status", names)
        self.assertIn("computer_control", names)
        self.assertIn("system_status", names)        # inline fallback list
        self.assertTrue(all(t["source"] in ("core", "action", "plugin") for t in tools))

    def test_catalog_with_declarations_is_preferred(self) -> None:
        tools = selfmodel._catalog([{"name": "only_tool", "description": "d"}])
        self.assertEqual([t["name"] for t in tools], ["only_tool"])


class SelfModelReportTests(_SelfCase):
    def test_identity_and_platform_facts(self) -> None:
        config_manager._write_config({
            "assistant_name": "MARK", "user_name": "Ada", "voice_name": "Puck",
        })
        snap = selfmodel.snapshot([{"name": "run_command", "description": "d"}])
        ident = snap["identity"]
        self.assertEqual(ident["assistant_name"], "MARK")
        self.assertEqual(ident["user_name"], "Ada")
        self.assertEqual(ident["voice"], "Puck")
        self.assertIn(ident["engine"], ("Gemini Live",))
        self.assertTrue(ident["platform"])
        self.assertIn("can_control_input", ident)

    def test_integration_status_reads_config(self) -> None:
        config_manager.save_github_config("ghp_test_token")
        config_manager.save_notion_config("secret_notion")
        snap = selfmodel.snapshot([{"name": "run_command", "description": "d"}])
        integ = snap["integrations"]
        self.assertEqual(integ["github"]["status"], "connected")
        self.assertEqual(integ["notion"]["status"], "configured")
        self.assertIn(integ["google"]["status"],
                      ("not configured", "not connected", "connected",
                       "unknown", "folder missing"))
        self.assertNotIn("ghp_test_token", selfmodel.report() or "")

    def test_broken_config_never_raises(self) -> None:
        with mock.patch.object(config_manager, "get_google_config",
                               side_effect=RuntimeError("disk gone")), \
             mock.patch.object(config_manager, "get_github_config",
                               side_effect=RuntimeError("disk gone")):
            snap = selfmodel.snapshot([{"name": "run_command", "description": "d"}])
            text = selfmodel.report()
        self.assertEqual(snap["integrations"]["google"]["status"], "unknown")
        self.assertIsInstance(text, str)
        self.assertTrue(text)

    def test_report_contains_tools_permissions_and_state(self) -> None:
        config_manager.save_github_config("ghp_test_token")
        snap = selfmodel.snapshot([
            {"name": "run_command", "description": "Runs any approved command"},
            {"name": "send_message", "description": "Sends a message"},
        ])
        text = selfmodel.report([
            {"name": "run_command", "description": "Runs any approved command"},
            {"name": "send_message", "description": "Sends a message"},
        ])
        self.assertIn("self-report", text)
        self.assertIn("What I can do (2 tools)", text)
        self.assertIn("- run_command: Runs any approved command", text)
        self.assertIn("What needs your explicit permission", text)
        self.assertIn("send_message", text)
        self.assertIn("GitHub: connected", text)
        self.assertIn("Live state:", text)
        self.assertIn("Limits:", text)
        self.assertEqual(snap["tool_count"], 2)

    def test_capabilities_permissions_limits_state_texts(self) -> None:
        decls = [{"name": "run_command", "description": "Runs any approved command"},
                 {"name": "self_status", "description": "Describes itself"}]
        caps = selfmodel.capabilities_text(decls)
        self.assertIn("2 tool(s)", caps)
        self.assertIn("self_status", caps)
        perms = selfmodel.permissions_text()
        for name in ("run_command", "send_message", "computer_settings", "/code"):
            self.assertIn(name, perms)
        self.assertIn("Approve", perms)
        limits = selfmodel.limits_text(decls)
        self.assertIn("out of reach", limits)
        state = selfmodel.state_text(decls)
        self.assertIn("2 tools", state)
        self.assertIn("input:", state)
        self.assertIn("coding job", state)
        self.assertIsInstance(selfmodel.snapshot(decls), dict)

    def test_prompt_block_is_compact_and_states_approval(self) -> None:
        decls = [{"name": "run_command", "description": "d"}]
        block = selfmodel.prompt_block(decls)
        self.assertLessEqual(len(block), 2400)
        self.assertIn("run_command", block)
        self.assertIn("approval", block.lower())
        self.assertIn("self_status", block)
        self.assertIn("drive input", block)
        self.assertIn("Tools available: 1", block)


class SelfCommandTests(_SelfCase):
    def test_non_self_text_returns_none(self) -> None:
        for text in ("", "hello", "/selfish", "/help", None, 42):
            self.assertIsNone(selfmodel.command(text))

    def test_self_command_variants(self) -> None:
        decls = [{"name": "run_command", "description": "Runs any approved command"}]
        selfmodel.register(decls)
        help_res = selfmodel.command("/self help")
        self.assertEqual(help_res["kind"], "reply")
        self.assertIn("/self capabilities", help_res["text"])
        caps = selfmodel.command("/self@JarvisBot capabilities")
        self.assertIn("run_command", caps["text"])
        perms = selfmodel.command("/self permissions")
        self.assertIn("run_command", perms["text"])
        goals = selfmodel.command("/self limits")
        self.assertTrue(goals["text"])
        state = selfmodel.command("/self state")
        self.assertIn("1 tools", state["text"])
        full = selfmodel.command("/self")
        self.assertIn("self-report", full["text"])
        unknown = selfmodel.command("/self whatever")
        self.assertIn("self-report", unknown["text"])

    def test_self_command_never_raises(self) -> None:
        with mock.patch.object(selfmodel, "report", side_effect=RuntimeError("boom")):
            out = selfmodel.command("/self")
        self.assertEqual(out["kind"], "reply")
        self.assertIn("unavailable", out["text"].lower())


class SelfStatusActionTests(_SelfCase):
    def test_actions_return_text(self) -> None:
        selfmodel.register([{"name": "run_command", "description": "Runs any approved command"}])
        for raw, expected in (("report", "self-report"),
                              ("capabilities", "run_command"),
                              ("permissions", "Approve"),
                              ("limits", "out of reach"),
                              ("state", "1 tools")):
            with self.subTest(raw=raw):
                out = action.self_status({"action": raw})
                self.assertIsInstance(out, str)
                self.assertTrue(out.strip())
                self.assertIn(expected, out)
        self.assertIn("self-report", action.self_status({}))
        self.assertIn("self-report", action.self_status(None))

    def test_unknown_action_and_failures(self) -> None:
        out = action.self_status({"action": "nonsense"})
        self.assertIn("Unknown action", out)
        self.assertIn("capabilities", out)
        with mock.patch.object(selfmodel, "report", side_effect=RuntimeError("boom")):
            out = action.self_status({"action": "report"})
        self.assertIn("Self-report failed", out)

    def test_tool_declaration_shape(self) -> None:
        tool = action.TOOL
        self.assertEqual(tool["name"], "self_status")
        self.assertEqual(tool["parameters"]["type"], "OBJECT")
        self.assertIn("action", tool["parameters"]["required"])
        self.assertTrue(callable(tool["handler"]))


class _FakeBridge(tg.TelegramBridge):
    def __init__(self) -> None:
        super().__init__()
        self._token = "test-token"
        self._http = object()
        self.sent: list[tuple[int, str]] = []

    def _send_raw(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return len(self.sent) + 100


class TelegramSelfTests(_SelfCase):
    def setUp(self) -> None:
        super().setUp()
        self.bridge = _FakeBridge()
        self.bridge._allowed = [111]
        selfmodel.register([{"name": "run_command", "description": "Runs any approved command"}])

    def test_help_mentions_self(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/help"})
        self.assertIn("/self", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_self_is_answered_directly(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/self"})
        self.assertIn("self-report", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/self capabilities"})
        self.assertIn("run_command", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_unpaired_chat_cannot_use_self(self) -> None:
        self.bridge._handle_message({"chat": {"id": 999}, "text": "/self"})
        self.assertIn("not paired", self.bridge.sent[-1][1].lower())

    def test_self_failure_is_reported(self) -> None:
        with mock.patch.object(selfmodel, "command", side_effect=RuntimeError("boom")):
            self.bridge._handle_message({"chat": {"id": 111}, "text": "/self"})
        self.assertIn("unavailable", self.bridge.sent[-1][1].lower())


if __name__ == "__main__":
    unittest.main()
