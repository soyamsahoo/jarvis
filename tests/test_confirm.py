"""core/confirm.py — approvals the model cannot forge.

Covers the shared desktop / phone / Telegram gate: the request sentence, the
one-slot pending payload, approve/deny outcomes and worker thread, id matching,
the ten-minute expiry timer, observer events, audit records, and failure paths.
"""
from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path

from core import audit, confirm


class ConfirmGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-confirm-")
        self._old_audit_dir = audit._AUDIT_DIR
        audit._AUDIT_DIR = Path(self._tmp.name) / "audit"
        audit.clear()

        self._saved = (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
                       confirm._listener, confirm.TIMEOUT_SECONDS)
        self.shown: list[tuple[str, str]] = []
        self.hidden: list[bool] = []
        self.logs: list[str] = []
        self.events: list[dict] = []
        confirm.bind(
            show=lambda t, d: self.shown.append((t, d)),
            hide=lambda: self.hidden.append(True),
            log=self.logs.append,
        )
        confirm.set_listener(self.events.append)

    def tearDown(self) -> None:
        with confirm._lock:
            confirm._pending = None
            confirm._cancel_timer_locked()
        (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
         confirm._listener, confirm.TIMEOUT_SECONDS) = self._saved
        audit._AUDIT_DIR = self._old_audit_dir
        audit.clear()
        self._tmp.cleanup()

    def _wait_for(self, predicate, timeout: float = 2.0) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if predicate():
                return True
            time.sleep(0.01)
        return bool(predicate())

    def test_timeout_is_ten_minutes(self) -> None:
        self.assertEqual(confirm.TIMEOUT_SECONDS, 600.0)

    def test_request_shows_banner_and_announces_pending(self) -> None:
        out = confirm.request("send_message", "Send a message to Ayse",
                              "Hello from JARVIS — cannot be taken back.",
                              lambda: "sent")
        self.assertTrue(out.startswith("[CONFIRMATION_PENDING]"))
        self.assertIn("Send a message to Ayse", out)
        self.assertEqual(self.shown, [("Send a message to Ayse",
                                       "Hello from JARVIS — cannot be taken back.")])
        self.assertIn("SYS: Awaiting confirmation — Send a message to Ayse", self.logs)

        pending = confirm.pending()
        self.assertEqual(len(pending), 1)
        item = pending[0]
        self.assertEqual(item["key"], "send_message")
        self.assertEqual(item["title"], "Send a message to Ayse")
        self.assertEqual(item["detail"], "Hello from JARVIS — cannot be taken back.")
        self.assertGreater(item["expires_in"], 590.0)
        self.assertLessEqual(item["expires_in"], 600.0)
        self.assertEqual(confirm.pending_title(), "Send a message to Ayse")

        self.assertEqual(len(self.events), 1)
        ev = self.events[0]
        self.assertEqual(ev["event"], "request")
        self.assertEqual(ev["id"], item["id"])
        self.assertEqual(ev["title"], item["title"])
        self.assertEqual(ev["timeout"], 600.0)

        recent = audit.recent(5)
        self.assertTrue(any(e["kind"] == "approval" and e["status"] == "pending"
                            for e in recent), recent)

    def test_approve_runs_callable_once_on_worker_thread(self) -> None:
        ran = threading.Event()
        threads: list[str] = []

        def work() -> str:
            threads.append(threading.current_thread().name)
            ran.set()
            return "sent."

        confirm.request("send_message", "Send it", "detail", work)
        pid = confirm.pending()[0]["id"]
        status = confirm.resolve(True, approval_id=pid, source="phone")

        self.assertEqual(status, "approved")
        self.assertTrue(ran.wait(2.0), "worker thread did not run")
        self.assertEqual(len(threads), 1)
        self.assertTrue(threads[0].startswith("confirm-send_message"))
        self.assertTrue(self._wait_for(
            lambda: any("Confirmed — Send it. sent." in line for line in self.logs)))
        self.assertEqual(len(self.hidden), 1)
        self.assertEqual(confirm.pending(), [])

        resolved = [e for e in self.events if e["event"] == "resolved"]
        self.assertEqual(resolved[-1]["accepted"], True)
        self.assertEqual(resolved[-1]["source"], "phone")
        self.assertEqual(resolved[-1]["id"], pid)

        entry = audit.recent(5)[0]
        self.assertEqual(entry["kind"], "approval")
        self.assertEqual(entry["status"], "approved")
        self.assertEqual(entry["extra"]["source"], "phone")
        self.assertEqual(entry["extra"]["approval_id"], pid)

        # A second answer has nothing left to resolve.
        self.assertEqual(confirm.resolve(True), "missing")

    def test_deny_does_not_run_callable(self) -> None:
        calls: list[int] = []
        confirm.request("shutdown", "Shut down the computer", "It will power off",
                        lambda: calls.append(1) or "done")

        status = confirm.resolve(False, source="desktop")

        self.assertEqual(status, "denied")
        time.sleep(0.05)
        self.assertEqual(calls, [])
        self.assertIn("SYS: Cancelled — Shut down the computer", self.logs)
        self.assertEqual(len(self.hidden), 1)
        resolved = [e for e in self.events if e["event"] == "resolved"][-1]
        self.assertEqual((resolved["accepted"], resolved["source"]), (False, "desktop"))
        self.assertEqual(audit.recent(1)[0]["status"], "denied")

    def test_wrong_or_missing_id_leaves_pending_alone(self) -> None:
        calls: list[int] = []
        confirm.request("send_message", "Send it", "detail",
                        lambda: calls.append(1) or "sent")
        self.assertEqual(confirm.resolve(True, approval_id="not-this-id"), "missing")
        self.assertEqual(confirm.pending_title(), "Send it")
        self.assertEqual(calls, [])
        self.assertEqual(self.hidden, [])
        # The real id (or omitting it, as the desktop banner does) still works.
        self.assertEqual(confirm.resolve(False), "denied")
        self.assertEqual(confirm.pending(), [])

    def test_no_pending_returns_missing_and_empty_list(self) -> None:
        self.assertEqual(confirm.resolve(True), "missing")
        self.assertEqual(confirm.pending(), [])
        self.assertEqual(confirm.pending_title(), "")

    def test_request_refused_when_no_interface_is_bound(self) -> None:
        confirm.bind(None, None, None)
        out = confirm.request("shutdown", "Shut down", "detail", lambda: "no")
        self.assertIn("cannot confirm", out)
        self.assertIn("not available", out)
        self.assertEqual(confirm.pending(), [])
        self.assertEqual(confirm.pending_title(), "")
        self.assertEqual(self.events, [])

    def test_show_failure_clears_pending_and_timer(self) -> None:
        def boom(title, detail):
            raise RuntimeError("banner broke")

        confirm.bind(boom, lambda: self.hidden.append(True), self.logs.append)
        out = confirm.request("shutdown", "Shut down", "detail", lambda: "no")
        self.assertIn("Could not ask for confirmation", out)
        self.assertIn("banner broke", out)
        self.assertEqual(confirm.pending(), [])
        self.assertEqual(confirm.resolve(True), "missing")
        self.assertEqual(self.events, [])

    def test_replacing_pending_cancels_old_timer_and_notifies(self) -> None:
        confirm.TIMEOUT_SECONDS = 0.15
        confirm.request("first", "First request", "d1", lambda: "1")
        first_id = confirm.pending()[0]["id"]
        confirm.request("second", "Second request", "d2", lambda: "2")
        second_id = confirm.pending()[0]["id"]
        self.assertNotEqual(first_id, second_id)
        self.assertEqual(confirm.pending_title(), "Second request")

        replaced = [e for e in self.events
                    if e["event"] == "resolved" and e["id"] == first_id]
        self.assertEqual(len(replaced), 1)
        self.assertEqual(replaced[0]["source"], "replaced")

        # The old timer must not expire the new request.
        time.sleep(0.08)
        self.assertEqual(confirm.pending_title(), "Second request")
        # The new request expires on its own ten-minute-check substitute.
        self.assertTrue(self._wait_for(lambda: confirm.pending() == [], 1.0))
        first_events = [e for e in self.events
                        if e["event"] == "resolved" and e["id"] == first_id]
        self.assertEqual(len(first_events), 1, "old request resolved twice")

    def test_timer_expires_request_and_cleans_up(self) -> None:
        confirm.TIMEOUT_SECONDS = 0.08
        ran: list[int] = []
        confirm.request("shutdown", "Shut down", "detail",
                        lambda: ran.append(1) or "no")

        self.assertTrue(self._wait_for(
            lambda: any(e.get("source") == "expired" for e in self.events), 2.0))
        self.assertEqual(confirm.pending(), [])
        self.assertEqual(confirm.pending_title(), "")
        self.assertEqual(len(self.hidden), 1)
        self.assertIn("SYS: Confirmation expired — Shut down", self.logs)
        self.assertEqual(audit.recent(1)[0]["status"], "expired")
        self.assertEqual(confirm.resolve(True), "missing")
        self.assertEqual(ran, [])

    def test_late_resolve_returns_expired_without_running(self) -> None:
        confirm.TIMEOUT_SECONDS = 0.05
        ran: list[int] = []
        confirm.request("shutdown", "Shut down", "detail",
                        lambda: ran.append(1) or "no")
        with confirm._lock:
            confirm._cancel_timer_locked()      # simulate the timer not having fired
        time.sleep(0.08)

        status = confirm.resolve(True, source="phone")

        self.assertEqual(status, "expired")
        self.assertEqual(ran, [])
        self.assertEqual(confirm.pending(), [])
        self.assertEqual(len(self.hidden), 1)
        self.assertEqual(audit.recent(1)[0]["status"], "expired")
        self.assertEqual(self.events[-1]["source"], "expired")
        self.assertEqual(self.events[-1]["accepted"], False)

    def test_listener_failure_does_not_break_the_gate(self) -> None:
        def bad_listener(event):
            raise RuntimeError("listener down")

        confirm.set_listener(bad_listener)
        out = confirm.request("send_message", "Send it", "detail", lambda: "ok")
        self.assertTrue(out.startswith("[CONFIRMATION_PENDING]"))
        self.assertEqual(confirm.resolve(False), "denied")
        self.assertEqual(confirm.pending(), [])

    def test_audit_jsonl_written_for_each_transition(self) -> None:
        confirm.request("send_message", "Send it", "detail", lambda: "ok")
        confirm.resolve(True, source="desktop")
        files = list((Path(self._tmp.name) / "audit").glob("*.jsonl"))
        self.assertEqual(len(files), 1)
        rows = [json.loads(line) for line in files[0].read_text(encoding="utf-8").splitlines()]
        statuses = [r["status"] for r in rows if r.get("kind") == "approval"]
        self.assertEqual(statuses, ["pending", "approved"])
        self.assertTrue(rows[-1]["extra"]["approval_id"])
        self.assertEqual(rows[-1]["extra"]["source"], "desktop")
        self.assertEqual(rows[-1]["extra"]["action"], "send_message")
        self.assertEqual(rows[-1]["name"], "Send it")


if __name__ == "__main__":
    unittest.main()
