"""actions/send_message.py — nothing leaves without the user pressing CONFIRM.

The model writes the tool arguments, so a parameter like `confirmed=yes` is a
convention, not a gate. These tests assert the property that matters: calling
the tool only ever *asks*; the sending thread starts inside the callable the
interface runs on CONFIRM.
"""
from __future__ import annotations

import threading
import unittest

from actions import send_message as action


class SendMessageConfirmTests(unittest.TestCase):
    def setUp(self) -> None:
        self._old_pyautogui = action._PYAUTOGUI
        self._old_send = action._send_and_report
        self._old_request = action.confirm.request
        self._old_pending = action.confirm.pending_title
        action._PYAUTOGUI = True

        self.requests: list[tuple] = []
        self.sent: list[tuple] = []
        self.sent_event = threading.Event()

        def fake_request(key, title, detail, run):
            self.requests.append((key, title, detail, run))
            return f"[CONFIRMATION_PENDING] {title}"

        def fake_send(player, platform, receiver, text):
            self.sent.append((player, platform, receiver, text))
            self.sent_event.set()

        action.confirm.request = fake_request
        action.confirm.pending_title = lambda: ""
        action._send_and_report = fake_send
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        action._PYAUTOGUI = self._old_pyautogui
        action._send_and_report = self._old_send
        action.confirm.request = self._old_request
        action.confirm.pending_title = self._old_pending

    def _call(self, **overrides):
        params = {
            "receiver": "Ayse",
            "message_text": "Running ten minutes late.",
            "platform": "WhatsApp",
        }
        params.update(overrides)
        return action.send_message(params)

    def test_a_call_only_asks_and_sends_nothing(self) -> None:
        result = self._call()

        self.assertTrue(result.startswith("[CONFIRMATION_PENDING]"))
        self.assertEqual(self.sent, [])
        self.assertEqual(len(self.requests), 1)
        key, title, detail, run = self.requests[0]
        self.assertEqual(key, "send_message")
        self.assertIn("Ayse", title)
        self.assertIn("WhatsApp", title)
        self.assertIn("Running ten minutes late.", detail)
        self.assertIn("cannot be taken back", detail)
        self.assertTrue(callable(run))

    def test_confirming_starts_exactly_one_send(self) -> None:
        self._call()
        run = self.requests[0][3]

        returned = run()
        self.assertTrue(self.sent_event.wait(2.0), "the send thread never ran")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][1:], ("WhatsApp", "Ayse",
                                            "Running ten minutes late."))
        self.assertIn("sending", returned)

    def test_a_second_request_does_not_stack_a_banner(self) -> None:
        action.confirm.pending_title = lambda: "Shut down the computer"

        result = self._call()

        self.assertTrue(result.startswith("[CONFIRMATION_PENDING]"))
        self.assertIn("Shut down the computer", result)
        self.assertEqual(self.requests, [])
        self.assertEqual(self.sent, [])

    def test_validation_happens_before_the_banner(self) -> None:
        self.assertIn("no recipient", self._call(receiver="   "))
        self.assertIn("no message text", self._call(message_text=""))
        self.assertEqual(self.requests, [])
        self.assertEqual(self.sent, [])

    def test_missing_pyautogui_fails_before_the_banner(self) -> None:
        action._PYAUTOGUI = False
        result = self._call()
        self.assertIn("PyAutoGUI", result)
        self.assertEqual(self.requests, [])

    def test_the_tool_description_mentions_the_gate(self) -> None:
        text = action.TOOL["description"].lower()
        self.assertIn("confirm", text)
        self.assertIn("never claim", text)


if __name__ == "__main__":
    unittest.main()
