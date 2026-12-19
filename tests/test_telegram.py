"""core/telegram.py — the Bot API bridge, pairing, allow-list and approvals.

No network is touched: a fake bridge overrides the outgoing calls so every
test asserts on what would have been sent.
"""
from __future__ import annotations

import json
import queue
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import audit, confirm, telegram as tg
from memory import config_manager


class TelegramConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-tg-cfg-")
        root = Path(self._tmp.name)
        self._old_dir, self._old_file = config_manager.CONFIG_DIR, config_manager.CONFIG_FILE
        config_manager.CONFIG_DIR = root
        config_manager.CONFIG_FILE = root / "api_keys.json"

    def tearDown(self) -> None:
        config_manager.CONFIG_DIR = self._old_dir
        config_manager.CONFIG_FILE = self._old_file
        self._tmp.cleanup()

    def test_missing_config_returns_empty_defaults(self) -> None:
        self.assertEqual(config_manager.get_telegram_config(),
                         {"bot_token": "", "allowed_chat_ids": []})

    def test_save_normalises_chat_ids_and_preserves_other_keys(self) -> None:
        config_manager._write_config({"gemini_api_key": "keep-me",
                                      "telegram_bot_token": "old"})
        saved = config_manager.save_telegram_config(
            bot_token=" 123:ABC ",
            allowed_chat_ids=["42", 42, -1001234567, "bad", True, "", None, 0],
        )
        self.assertEqual(saved, {"bot_token": "123:ABC",
                                 "allowed_chat_ids": [42, -1001234567]})
        on_disk = json.loads(config_manager.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertEqual(on_disk["gemini_api_key"], "keep-me")
        self.assertEqual(on_disk["telegram_bot_token"], "123:ABC")
        self.assertEqual(on_disk["telegram_allowed_chat_ids"], [42, -1001234567])

    def test_none_leaves_fields_alone_and_empty_token_removes(self) -> None:
        config_manager.save_telegram_config(bot_token="tok", allowed_chat_ids=[7])
        same = config_manager.save_telegram_config()
        self.assertEqual(same, {"bot_token": "tok", "allowed_chat_ids": [7]})

        only_ids = config_manager.save_telegram_config(allowed_chat_ids=[8, 9])
        self.assertEqual(only_ids, {"bot_token": "tok", "allowed_chat_ids": [8, 9]})

        cleared = config_manager.save_telegram_config(bot_token="")
        self.assertEqual(cleared, {"bot_token": "", "allowed_chat_ids": [8, 9]})
        on_disk = json.loads(config_manager.CONFIG_FILE.read_text(encoding="utf-8"))
        self.assertNotIn("telegram_bot_token", on_disk)

    def test_chat_id_normalisation_handles_bare_values_and_overflow(self) -> None:
        self.assertEqual(config_manager._normalise_chat_ids("-100999"), [-100999])
        self.assertEqual(config_manager._normalise_chat_ids(12), [12])
        self.assertEqual(config_manager._normalise_chat_ids(True), [])
        self.assertEqual(config_manager._normalise_chat_ids(["9" * 30]), [])
        self.assertEqual(len(config_manager._normalise_chat_ids(range(1, 80))), 50)


class TelegramHelperTests(unittest.TestCase):
    def test_chat_id_of(self) -> None:
        self.assertEqual(tg.chat_id_of(123), 123)
        self.assertEqual(tg.chat_id_of(" -10042 "), -10042)
        self.assertIsNone(tg.chat_id_of(None))
        self.assertIsNone(tg.chat_id_of(True))
        self.assertIsNone(tg.chat_id_of("abc"))
        self.assertIsNone(tg.chat_id_of(0))

    def test_keyboard_and_callback_round_trip(self) -> None:
        kb = tg.approval_keyboard("abc123")
        self.assertEqual(len(kb["inline_keyboard"]), 1)
        row = kb["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in row], ["✅ Approve", "❌ Deny"])
        accept = tg.parse_callback(row[0]["callback_data"])
        deny = tg.parse_callback(row[1]["callback_data"])
        self.assertEqual(accept, ("abc123", True))
        self.assertEqual(deny, ("abc123", False))
        self.assertIsNone(tg.parse_callback("ap:abc:2"))
        self.assertIsNone(tg.parse_callback("something"))
        self.assertIsNone(tg.parse_callback(None))

    def test_format_approval_request_mentions_expiry(self) -> None:
        text = tg.format_approval_request("Send a message", "Hello", 600.0)
        self.assertIn("APPROVAL REQUIRED", text)
        self.assertIn("Send a message", text)
        self.assertIn("Hello", text)
        self.assertIn("10 min", text)

    def test_pair_code_is_single_use_and_expires(self) -> None:
        code = tg.new_pair_code(60)
        self.assertEqual(len(code), tg._PAIR_LEN)
        self.assertFalse(tg._consume_pair_code("WRONG123"))
        self.assertTrue(tg._consume_pair_code(code.lower()))
        self.assertFalse(tg._consume_pair_code(code), "code was reusable")

        short = tg.new_pair_code(60)
        with tg._pair_lock:
            tg._pair_codes[short] = time.time() - 1      # already past its TTL
        self.assertFalse(tg._consume_pair_code(short))


class FakeBridge(tg.TelegramBridge):
    """A bridge with the network replaced by recorders."""

    def __init__(self) -> None:
        super().__init__()
        self._token = "test-token"
        self._http = object()
        self.sent: list[tuple[int, str, object]] = []
        self.calls: list[tuple[str, dict]] = []
        self.edits: list[tuple[int, int, str]] = []

    def _call(self, method: str, payload=None, timeout=None) -> dict:
        payload = dict(payload or {})
        self.calls.append((method, payload))
        return {"ok": True, "result": {"message_id": len(self.sent) + 100}}

    def _send_raw(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text, reply_markup))
        return len(self.sent) + 100

    def _finish_approval_message(self, chat_id, message_id, text):
        self.edits.append((chat_id, message_id, text))


class TelegramBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-tg-test-")
        root = Path(self._tmp.name)
        self._old_dir, self._old_file = config_manager.CONFIG_DIR, config_manager.CONFIG_FILE
        config_manager.CONFIG_DIR = root
        config_manager.CONFIG_FILE = root / "api_keys.json"
        self._old_audit = audit._AUDIT_DIR
        audit._AUDIT_DIR = root / "audit"
        audit.clear()
        with tg._pair_lock:
            tg._pair_codes.clear()
        self.bridge = FakeBridge()
        self.bridge._allowed = [111]
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        config_manager.CONFIG_DIR = self._old_dir
        config_manager.CONFIG_FILE = self._old_file
        audit._AUDIT_DIR = self._old_audit
        audit.clear()
        with tg._pair_lock:
            tg._pair_codes.clear()
        self._tmp.cleanup()

    # ── outgoing API safety ────────────────────────────────────────────────

    def test_call_failure_never_leaks_the_token(self) -> None:
        bridge = tg.TelegramBridge()
        bridge._token = "123456:SUPER-SECRET-TOKEN"
        bridge._api_base = "https://api.telegram.org"

        class BoomHTTP:
            def post(self, url, json=None, timeout=None):
                raise ConnectionError(f"failed posting to {url}")

        bridge._http = BoomHTTP()
        out = bridge._call("getMe")
        self.assertFalse(out["ok"])
        self.assertEqual(out["exception"], "ConnectionError")
        self.assertNotIn("SECRET", repr(out))
        self.assertEqual(bridge._send_raw(111, "hi"), None)

    # ── incoming messages ──────────────────────────────────────────────────

    def test_unpaired_chat_cannot_queue_commands_and_is_rate_limited(self) -> None:
        for _ in range(2):
            self.bridge._handle_message({"chat": {"id": 999}, "text": "shut down"})
        self.assertIsNone(self.bridge.next_command())
        self.assertEqual(len(self.bridge.sent), 1)
        self.assertIn("not paired", self.bridge.sent[0][1])
        denied = [e for e in audit.recent(5) if e["kind"] == "telegram"]
        self.assertTrue(any(e["status"] == "denied" for e in denied))

    def test_paired_chat_command_is_queued_and_logged(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "  open notepad  "})
        item = self.bridge.next_command()
        self.assertEqual(item, {"text": "open notepad", "chat_id": 111})
        self.assertIsNone(self.bridge.next_command())

    def test_help_and_id_do_not_reach_the_session(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/help"})
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/id@JarvisBot"})
        self.assertIsNone(self.bridge.next_command())
        self.assertEqual(len(self.bridge.sent), 2)
        self.assertIn("Chat id: 111", self.bridge.sent[1][1])

    def test_pair_code_adds_chat_and_saves_it(self) -> None:
        config_manager.save_telegram_config(bot_token="tok", allowed_chat_ids=[111])
        code = tg.new_pair_code()
        self.bridge._handle_message({"chat": {"id": 222}, "text": f"/pair {code}"})
        self.assertIn(222, self.bridge._allowed)
        self.assertEqual(config_manager.get_telegram_config()["allowed_chat_ids"],
                         [111, 222])
        self.assertIn("Paired", self.bridge.sent[-1][1])

        # Same code again is refused — a pairing code is single-use.
        self.bridge._handle_message({"chat": {"id": 333}, "text": f"/pair {code}"})
        self.assertNotIn(333, self.bridge._allowed)

    def test_bad_pair_code_does_not_allow(self) -> None:
        self.bridge._handle_message({"chat": {"id": 222}, "text": "/pair NOPE1234"})
        self.assertNotIn(222, self.bridge._allowed)
        self.assertIn("invalid", self.bridge.sent[-1][1].lower())

    def test_full_queue_replies_busy(self) -> None:
        self.bridge._commands = queue.Queue(maxsize=1)
        self.bridge._commands.put_nowait({"text": "first", "chat_id": 111})
        self.bridge._handle_message({"chat": {"id": 111}, "text": "second"})
        self.assertIn("busy", self.bridge.sent[-1][1].lower())

    # ── outgoing messages / turn replies ──────────────────────────────────

    def test_send_message_only_to_allowed_chats(self) -> None:
        self.assertTrue(self.bridge.send_message("hello", 111))
        self.assertFalse(self.bridge.send_message("hello", 999))
        self.assertFalse(self.bridge.send_message("hello"))
        item = self.bridge._outbox.get_nowait()
        self.assertEqual(item["kind"], "message")
        self.assertEqual(item["chat_id"], 111)

    def test_reply_for_turn_goes_to_originating_chat_once(self) -> None:
        self.bridge.mark_turn(111)
        self.assertTrue(self.bridge.reply_for_turn("The answer is 42."))
        self.assertFalse(self.bridge.reply_for_turn("second reply"))
        item = self.bridge._outbox.get_nowait()
        self.assertEqual(item, {"kind": "message", "chat_id": 111,
                                "text": "The answer is 42."})
        self.assertFalse(self.bridge.reply_for_turn("   "))

    def test_stale_turn_is_skipped(self) -> None:
        self.bridge._turns.put_nowait({"chat_id": 111, "at": time.time() - 9999})
        self.assertFalse(self.bridge.reply_for_turn("too late"))
        self.assertTrue(self.bridge._turns.empty())

    def test_cancel_turn_removes_pending(self) -> None:
        self.bridge.mark_turn(111)
        self.bridge.cancel_turn()
        self.assertFalse(self.bridge.reply_for_turn("dropped"))

    # ── approvals over Telegram ────────────────────────────────────────────

    def test_request_event_posts_keyboard_and_resolved_edits(self) -> None:
        self.bridge._handle_approval_event({
            "event": "request", "id": "ap1", "key": "send_message",
            "title": "Send a message to Ayse", "detail": "Hello",
            "timeout": 600.0,
        })
        self.assertEqual(len(self.bridge.sent), 1)
        chat_id, text, markup = self.bridge.sent[0]
        self.assertEqual(chat_id, 111)
        self.assertIn("Send a message to Ayse", text)
        self.assertIn("10 min", text)
        self.assertEqual(markup, tg.approval_keyboard("ap1"))

        self.bridge._handle_approval_event({
            "event": "resolved", "id": "ap1", "title": "Send a message to Ayse",
            "accepted": True, "source": "phone",
        })
        self.assertEqual(self.bridge.edits, [(111, 101, "✅ Approved via phone — Send a message to Ayse")])

        # A duplicate resolved event has nothing left to edit.
        self.bridge._handle_approval_event({
            "event": "resolved", "id": "ap1", "title": "x",
            "accepted": False, "source": "desktop",
        })
        self.assertEqual(len(self.bridge.edits), 1)

    def test_expired_event_edits_to_expired(self) -> None:
        self.bridge._handle_approval_event({
            "event": "request", "id": "ap2", "title": "Shut down the computer",
            "detail": "", "timeout": 600.0,
        })
        self.bridge._handle_approval_event({
            "event": "resolved", "id": "ap2", "title": "Shut down the computer",
            "accepted": False, "source": "expired",
        })
        self.assertEqual(self.bridge.edits[-1][2], "⌛ Expired — Shut down the computer")

    def test_on_approval_queues_only_known_events(self) -> None:
        self.bridge.on_approval({"event": "request", "id": "x", "title": "T"})
        self.bridge.on_approval({"event": "other"})
        self.bridge.on_approval("not a dict")            # type: ignore[arg-type]
        self.assertEqual(self.bridge._outbox.qsize(), 1)

    # ── callback queries (the 1-tap buttons) ───────────────────────────────

    def _callback(self, data: str, chat_id=111) -> dict:
        return {"id": "cb1", "data": data,
                "message": {"chat": {"id": chat_id}, "message_id": 555}}

    def test_callback_from_allowed_chat_resolves_approval(self) -> None:
        ran: list[int] = []
        saved = (confirm._show_cb, confirm._hide_cb, confirm._log_cb)
        confirm.bind(lambda t, d: None, lambda: None, lambda m: None)
        try:
            confirm.request("send_message", "Send a message", "Hello",
                            lambda: ran.append(1) or "sent")
            pid = confirm.pending()[0]["id"]

            self.bridge._handle_callback(self._callback(f"ap:{pid}:1"))

            end = time.monotonic() + 2.0
            while not ran and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual(ran, [1])
            self.assertEqual(confirm.pending(), [])
            answers = [p for m, p in self.bridge.calls if m == "answerCallbackQuery"]
            self.assertEqual(answers[-1]["text"], "✅ Approved")
            # Result event went to the listener (confirm) -> not registered on
            # this fake bridge, so the callback edits its own message directly.
            self.assertEqual(self.bridge.edits[-1], (111, 555, "✅ Approved"))
        finally:
            with confirm._lock:
                confirm._pending = None
                confirm._cancel_timer_locked()
            confirm._show_cb, confirm._hide_cb, confirm._log_cb = saved

    def test_callback_from_unpaired_chat_is_refused(self) -> None:
        self.bridge._handle_callback(self._callback("ap:ap1:1", chat_id=999))
        answers = [p for m, p in self.bridge.calls if m == "answerCallbackQuery"]
        self.assertEqual(answers[-1]["text"], "Not authorized.")
        self.assertEqual(self.bridge.edits, [])

    def test_callback_for_missing_approval_removes_buttons(self) -> None:
        with mock.patch.object(confirm, "resolve", return_value="missing") as res:
            self.bridge._handle_approval_event({"event": "request", "id": "gone",
                                                "title": "Old", "timeout": 600.0})
            self.bridge._handle_callback(self._callback("ap:gone:0"))
        res.assert_called_once_with(False, approval_id="gone", source="telegram")
        answers = [p for m, p in self.bridge.calls if m == "answerCallbackQuery"]
        self.assertEqual(answers[-1]["text"], "No longer active")
        self.assertEqual(self.bridge.edits[-1], (111, 555, "No longer active"))

    def test_callback_for_expired_approval_reports_expired(self) -> None:
        with mock.patch.object(confirm, "resolve", return_value="expired"):
            self.bridge._handle_callback(self._callback("ap:old:1"))
        answers = [p for m, p in self.bridge.calls if m == "answerCallbackQuery"]
        self.assertEqual(answers[-1]["text"], "⌛ Expired")
        self.assertEqual(self.bridge.edits[-1], (111, 555, "⌛ Expired"))

    def test_unknown_callback_data_is_answered_without_resolving(self) -> None:
        with mock.patch.object(confirm, "resolve") as res:
            self.bridge._handle_callback(self._callback("nonsense"))
        res.assert_not_called()
        answers = [p for m, p in self.bridge.calls if m == "answerCallbackQuery"]
        self.assertEqual(answers[-1]["text"], "Unknown action.")

    # ── lifecycle without a token ──────────────────────────────────────────

    def test_start_without_token_returns_false_and_stops_cleanly(self) -> None:
        bridge = tg.TelegramBridge()
        with mock.patch.object(config_manager, "get_telegram_config",
                               return_value={"bot_token": "", "allowed_chat_ids": []}):
            self.assertFalse(bridge.start())
        self.assertFalse(bridge.running)
        bridge.stop()
        self.assertFalse(bridge.running)


if __name__ == "__main__":
    unittest.main()
