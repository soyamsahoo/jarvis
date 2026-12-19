"""dashboard/server.py - the read-only HUD endpoints the phone sheet uses.

These tests exercise the HTTP contract only. They deliberately do not start
uvicorn: `TestClient` runs the ASGI app in-process, which is enough to prove
the auth gate and the payload shape without opening a port.
"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core import audit, watches
from core.watches import WatchEngine

try:
    from fastapi.testclient import TestClient
    from dashboard.server import DashboardServer
    _HAVE_DASHBOARD = True
except Exception:                                       # optional dependency
    _HAVE_DASHBOARD = False


@unittest.skipUnless(_HAVE_DASHBOARD, "fastapi / httpx not installed")
class DashboardHudTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-dash-test-")
        root = Path(self._tmp.name)

        self._old_engine = watches._ENGINE
        self.engine = WatchEngine(store=root / "watches.json")
        self.engine.add("file", str(root), pattern="*.mp4",
                        message="Your render finished")
        self.engine.add("process", "chrome", mode="start",
                        message="Chrome opened")
        watches._ENGINE = self.engine

        self._old_audit_dir = audit._AUDIT_DIR
        audit._AUDIT_DIR = root / "audit"
        audit.clear()

        self.server = DashboardServer()
        self.token = "unit-test-token"
        self.server._tokens[self.token] = time.time()
        self.client = TestClient(self.server.app)
        self.headers = {"Authorization": f"Bearer {self.token}"}

        self.addCleanup(self._restore)

    def _restore(self) -> None:
        audit.clear()
        audit._AUDIT_DIR = self._old_audit_dir
        watches._ENGINE = self._old_engine
        self._tmp.cleanup()

    def test_hud_endpoints_require_a_token(self) -> None:
        for path in ("/api/watches", "/api/activity", "/api/context"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 401)
                bad = {"Authorization": "Bearer not-a-real-token"}
                self.assertEqual(self.client.get(path, headers=bad).status_code, 401)

    def test_watches_payload_is_compact_and_complete(self) -> None:
        response = self.client.get("/api/watches", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["total"], 2)
        self.assertEqual(data["active"], 2)
        first = data["watches"][0]
        for key in ("id", "summary", "message", "enabled", "fired", "last_age"):
            self.assertIn(key, first)
        self.assertIsNone(first["last_age"])       # never fired

    def test_activity_is_newest_first_and_carries_status(self) -> None:
        audit.record("tool", "open_app", "Chrome opened", status="ok",
                     duration_ms=412)
        audit.record("tool", "web_search", "connection reset by peer",
                     status="error", duration_ms=2107)

        response = self.client.get("/api/activity", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        items = response.json()["activity"]
        self.assertEqual([e["name"] for e in items],
                         ["web_search", "open_app"])
        self.assertEqual(items[0]["status"], "error")
        self.assertEqual(items[0]["ms"], 2107)
        self.assertTrue(all(e["age"] is not None for e in items))

    def test_context_endpoint_reads_the_cache(self) -> None:
        from core import awareness
        old_snapshot, old_line = awareness.snapshot, awareness.summary_line
        awareness.snapshot = lambda: {
            "available": True, "app": "Code.exe", "title": "context.py",
            "is_idle": False, "idle_seconds": 4, "active_for": 720,
            "in_app_for": 720,
        }
        awareness.summary_line = lambda: "CODE · 12m"
        try:
            response = self.client.get("/api/context", headers=self.headers)
        finally:
            awareness.snapshot, awareness.summary_line = old_snapshot, old_line

        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["available"])
        self.assertEqual(data["app"], "Code.exe")
        self.assertEqual(data["active_for"], 720)
        self.assertEqual(data["line"], "CODE · 12m")

    def test_page_carries_the_hud_sheet(self) -> None:
        html = self.client.get("/").text
        for marker in ('id="hud-btn"', 'id="sheet"', "/api/watches",
                       "/api/activity", "/api/context", "toggleHud",
                       "/api/approvals", "/api/approval", "_onApproval",
                       "APPROVAL REQUIRED", "/api/code/status",
                       "/api/code/cancel", "cancelCodeJob", "refreshCodeJob",
                       "Refresh Progress"):
            self.assertIn(marker, html)

    # ── coding job: phone status + cancel controls ────────────────────────

    def test_code_endpoints_require_a_token(self) -> None:
        self.assertEqual(self.client.get("/api/code/status").status_code, 401)
        self.assertEqual(self.client.post("/api/code/cancel").status_code, 401)
        bad = {"Authorization": "Bearer not-a-real-token"}
        self.assertEqual(self.client.get("/api/code/status", headers=bad).status_code, 401)
        self.assertEqual(self.client.post("/api/code/cancel", headers=bad).status_code, 401)

    def test_code_status_returns_the_dispatch_payload(self) -> None:
        from actions import dev_agent
        snap = {
            "folder": "proj-a", "status": "working", "model": "gemini-test",
            "request": "fix the login bug", "summary": "Fix login",
            "files": {"main.py": {"state": "done", "action": "edit"},
                      "ui.py": {"state": "broken"}},
            "steps": [[1.5, "read main.py"]],
            "started": time.time() - 5, "finished": None,
            "result": "",
        }
        with mock.patch.object(dev_agent, "job_snapshot", return_value=dict(snap)), \
             mock.patch.object(dev_agent, "is_busy", return_value=True), \
             mock.patch.object(dev_agent, "is_cancelling", return_value=False):
            response = self.client.get("/api/code/status", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertTrue(data["has_job"])
        self.assertTrue(data["running"])
        self.assertEqual(data["folder"], "proj-a")
        self.assertEqual(data["files_done"], 1)
        self.assertEqual(data["files_total"], 2)
        self.assertEqual(data["files_failed"], 1)
        self.assertIn("Coding job on 'proj-a' — running", data["text"])
        self.assertIn("Progress: 1/2 file(s) done, 1 need a look", data["text"])
        self.assertIn("read main.py", data["text"])
        # Same words as the /code status command.
        from core import dispatch
        with mock.patch.object(dev_agent, "job_snapshot", return_value=dict(snap)), \
             mock.patch.object(dev_agent, "is_busy", return_value=True), \
             mock.patch.object(dev_agent, "is_cancelling", return_value=False):
            cmd = dispatch.command("/code status")
        self.assertEqual(cmd.get("text"), data["text"])

    def test_code_cancel_when_idle_reports_no_job(self) -> None:
        from actions import dev_agent
        with mock.patch.object(dev_agent, "is_busy", return_value=False), \
             mock.patch.object(dev_agent, "cancel_job", return_value=False) as cancel:
            response = self.client.post("/api/code/cancel", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertFalse(data["ok"])
        self.assertIn("No coding job is running right now", data["text"])
        cancel.assert_called_once()

    def test_code_cancel_active_job_uses_dispatch_plumbing(self) -> None:
        from actions import dev_agent
        with mock.patch.object(dev_agent, "is_busy", return_value=True), \
             mock.patch.object(dev_agent, "busy_name", return_value="proj-a"), \
             mock.patch.object(dev_agent, "cancel_job", return_value=True), \
             mock.patch.object(dev_agent, "job_snapshot", return_value={}), \
             mock.patch.object(dev_agent, "is_cancelling", return_value=True):
            response = self.client.post("/api/code/cancel", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertTrue(data["ok"])
        self.assertIn("Cancelling the coding job on 'proj-a'", data["text"])
        self.assertIn("status", data)
        entries = [e for e in audit.recent(10) if e["kind"] == "dispatch"]
        self.assertTrue(any("cancel requested" in str(e.get("detail", "")).lower()
                            for e in entries), entries)

    # ── approvals: phone one-tap endpoints ────────────────────────────────

    def _reset_confirm(self) -> None:
        from core import confirm
        with confirm._lock:
            confirm._pending = None
            confirm._cancel_timer_locked()

    def test_approval_endpoints_require_a_token(self) -> None:
        self.assertEqual(self.client.get("/api/approvals").status_code, 401)
        self.assertEqual(self.client.post("/api/approval", json={"id": "x", "accept": True}).status_code, 401)
        bad = {"Authorization": "Bearer not-a-real-token"}
        self.assertEqual(self.client.get("/api/approvals", headers=bad).status_code, 401)
        self.assertEqual(self.client.post("/api/approval", headers=bad,
                                          json={"id": "x", "accept": True}).status_code, 401)

    def test_phone_lists_and_resolves_an_approval(self) -> None:
        from core import confirm
        saved = (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
                 confirm._listener, confirm.TIMEOUT_SECONDS)
        events: list[dict] = []
        shown: list[tuple[str, str]] = []
        hidden: list[bool] = []
        ran: list[int] = []
        confirm.bind(lambda t, d: shown.append((t, d)),
                     lambda: hidden.append(True), lambda m: None)
        confirm.set_listener(events.append)
        try:
            out = confirm.request("send_message", "Send a message to Ayse",
                                  "Hello — cannot be taken back.",
                                  lambda: ran.append(1) or "sent")
            self.assertTrue(out.startswith("[CONFIRMATION_PENDING]"))

            listed = self.client.get("/api/approvals", headers=self.headers)
            self.assertEqual(listed.status_code, 200)
            approvals = listed.json()["approvals"]
            self.assertEqual(len(approvals), 1)
            aid = approvals[0]["id"]
            self.assertEqual(approvals[0]["title"], "Send a message to Ayse")
            self.assertGreater(approvals[0]["expires_in"], 590.0)

            # Malformed bodies are refused without touching the request.
            self.assertEqual(self.client.post("/api/approval", headers=self.headers,
                                              content=b"not json").status_code, 400)
            self.assertEqual(self.client.post("/api/approval", headers=self.headers,
                                              json=["id", True]).status_code, 400)
            self.assertEqual(self.client.post("/api/approval", headers=self.headers,
                                              json={"id": aid, "accept": "maybe"}).status_code, 400)
            self.assertEqual(self.client.post("/api/approval", headers=self.headers,
                                              json={"accept": True}).status_code, 400)
            self.assertEqual(confirm.pending()[0]["id"], aid)

            # A wrong id is a 404 and leaves the real request live.
            wrong = self.client.post("/api/approval", headers=self.headers,
                                     json={"id": "not-this-id", "accept": True})
            self.assertEqual(wrong.status_code, 404)
            self.assertEqual(confirm.pending()[0]["id"], aid)

            ok = self.client.post("/api/approval", headers=self.headers,
                                  json={"id": aid, "accept": True})
            self.assertEqual(ok.status_code, 200)
            self.assertEqual(ok.json(), {"ok": True, "status": "approved"})

            end = time.monotonic() + 2.0
            while not ran and time.monotonic() < end:
                time.sleep(0.01)
            self.assertEqual(ran, [1])
            self.assertEqual(confirm.pending(), [])
            self.assertEqual(self.client.get("/api/approvals", headers=self.headers).json(),
                             {"approvals": []})

            # Resolving again is a 404: the approval is gone.
            again = self.client.post("/api/approval", headers=self.headers,
                                     json={"id": aid, "accept": False})
            self.assertEqual(again.status_code, 404)

            resolved = [e for e in events if e["event"] == "resolved"][-1]
            self.assertEqual((resolved["accepted"], resolved["source"]),
                             (True, "phone"))
            entries = [e for e in audit.recent(5) if e["kind"] == "approval"]
            self.assertEqual(entries[0]["status"], "approved")
            self.assertEqual(entries[0]["extra"]["source"], "phone")
            self.assertEqual(entries[0]["extra"]["approval_id"], aid)
        finally:
            self._reset_confirm()
            (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
             confirm._listener, confirm.TIMEOUT_SECONDS) = saved

    def test_phone_can_deny_with_decision_word(self) -> None:
        from core import confirm
        saved = (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
                 confirm._listener, confirm.TIMEOUT_SECONDS)
        ran: list[int] = []
        confirm.bind(lambda t, d: None, lambda: None, lambda m: None)
        confirm.set_listener(None)
        try:
            confirm.request("shutdown", "Shut down the computer", "detail",
                            lambda: ran.append(1) or "no")
            aid = confirm.pending()[0]["id"]
            resp = self.client.post("/api/approval", headers=self.headers,
                                    json={"id": aid, "decision": "deny"})
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["status"], "denied")
            self.assertEqual(ran, [])
            self.assertEqual(confirm.pending(), [])
        finally:
            self._reset_confirm()
            (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
             confirm._listener, confirm.TIMEOUT_SECONDS) = saved

    def test_expired_approval_returns_410(self) -> None:
        from core import confirm
        saved = (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
                 confirm._listener, confirm.TIMEOUT_SECONDS)
        confirm.bind(lambda t, d: None, lambda: None, lambda m: None)
        confirm.set_listener(None)
        confirm.TIMEOUT_SECONDS = 0.05
        try:
            confirm.request("shutdown", "Shut down the computer", "detail", lambda: "no")
            aid = confirm.pending()[0]["id"]
            with confirm._lock:
                confirm._cancel_timer_locked()      # simulate a late timer
            time.sleep(0.08)
            resp = self.client.post("/api/approval", headers=self.headers,
                                    json={"id": aid, "accept": True})
            self.assertEqual(resp.status_code, 410)
            self.assertEqual(resp.json()["ok"], False)
            self.assertEqual(confirm.pending(), [])
            entries = [e for e in audit.recent(5) if e["kind"] == "approval"]
            self.assertEqual(entries[0]["status"], "expired")
        finally:
            self._reset_confirm()
            (confirm._show_cb, confirm._hide_cb, confirm._log_cb,
             confirm._listener, confirm.TIMEOUT_SECONDS) = saved


class DashboardNetworkTests(unittest.TestCase):
    """The address the QR points at, and the things that make it unreachable.

    Pure helpers around `dashboard.server` — no socket is opened. These cover
    the failures that look exactly like "the server is off" from a phone.
    """

    def setUp(self) -> None:
        from dashboard import server as srv
        self.srv = srv
        self._cache = srv._BLOCK_CACHE
        self._net = srv._NET_CACHE

    def tearDown(self) -> None:
        self.srv._BLOCK_CACHE = self._cache
        self.srv._NET_CACHE = self._net

    def test_lan_addresses_outrank_virtual_adapters(self) -> None:
        score = self.srv._ip_score
        self.assertGreater(score("Wi-Fi", "192.168.1.20"),
                           score("vEthernet (WSL)", "172.24.0.1"))
        self.assertGreater(score("Ethernet", "10.0.0.5"),
                           score("Tailscale", "100.64.0.7"))
        self.assertGreater(score("Wi-Fi", "192.168.1.20"),
                           score("Wi-Fi", "10.0.0.5"))
        self.assertGreater(score("Ethernet", "172.16.5.4"),
                           score("Ethernet", "203.0.113.9"))

    def test_no_candidate_is_loopback_or_link_local(self) -> None:
        for ip in self.srv.local_ip_candidates():
            self.assertFalse(ip.startswith("127."), ip)
            self.assertFalse(ip.startswith("169.254."), ip)

    def test_forgetting_the_cache_forces_a_re_read(self) -> None:
        self.srv._BLOCK_CACHE = [("x", "y")]
        self.assertEqual(self.srv.blocking_firewall_rules(), [("x", "y")])
        self.srv.forget_firewall_cache()
        self.assertIsNone(self.srv._BLOCK_CACHE)

    def test_public_network_warning_is_silent_when_private(self) -> None:
        old = self.srv.network_is_public
        try:
            self.srv.network_is_public = lambda: False
            self.assertEqual(self.srv.public_network_warning(), "")
            self.srv.network_is_public = lambda: True
            self.assertIn("Public", self.srv.public_network_warning())
        finally:
            self.srv.network_is_public = old

    @unittest.skipUnless(sys.platform == "win32", "Windows network profiles")
    def test_network_profile_is_read_once_per_minute(self) -> None:
        import subprocess
        now = self.srv.time.time
        calls = []
        old_run = subprocess.run

        class R:
            stdout = "1\n"

        def fake_run(*a, **k):
            calls.append(1)
            return R()

        try:
            self.srv._NET_CACHE = (0.0, False)
            subprocess.run = fake_run
            first = self.srv.network_is_public()
            second = self.srv.network_is_public()
        finally:
            subprocess.run = old_run
        self.assertEqual(first, second)
        self.assertEqual(len(calls), 1)

    def test_fix_profile_on_private_network_is_a_no_op(self) -> None:
        old = self.srv.network_is_public
        try:
            self.srv.network_is_public = lambda: False
            if sys.platform == "win32":
                self.assertTrue(self.srv.fix_network_profile())
            else:
                self.assertFalse(self.srv.fix_network_profile())
        finally:
            self.srv.network_is_public = old

    def test_urls_switch_with_https_but_manual_always_uses_the_http_port(self) -> None:
        import dashboard.server as srv
        old = srv.DashboardServer._ssl_enabled
        try:
            fake = object.__new__(srv.DashboardServer)
            fake._ip = "192.168.1.9"
            srv.DashboardServer._ssl_enabled = staticmethod(lambda: False)
            self.assertEqual(fake.get_url(), "http://192.168.1.9:8000")
            srv.DashboardServer._ssl_enabled = staticmethod(lambda: True)
            self.assertEqual(fake.get_url(), "https://192.168.1.9:8001")
            self.assertEqual(fake.get_manual_url(), "192.168.1.9:8000")
        finally:
            srv.DashboardServer._ssl_enabled = old


class DashboardPythonwTests(unittest.TestCase):
    """The dashboard must start under the desktop shortcut (pythonw.exe).

    Under pythonw sys.stdout and sys.stderr are None. uvicorn's default logging
    setup calls sys.stdout.isatty() while building its Config, which killed
    `dashboard.serve()` before the socket was ever bound — the HUD stayed up
    and the phone got connection refused. `_uvicorn_config` must therefore
    build its Config with the default log config disabled.
    """

    @unittest.skipUnless(_HAVE_DASHBOARD, "fastapi / uvicorn not installed")
    def test_config_survives_none_std_streams(self) -> None:
        from dashboard.server import DashboardServer
        saved = (sys.stdout, sys.stderr)
        try:
            sys.stdout = None
            sys.stderr = None
            cfg = DashboardServer._uvicorn_config(object(), host="0.0.0.0",
                                                   port=8000)
        finally:
            sys.stdout, sys.stderr = saved
        self.assertIsNone(cfg.log_config)
        self.assertFalse(cfg.access_log)
        self.assertEqual(cfg.port, 8000)

    def test_a_failing_server_is_recorded_for_the_ui(self) -> None:
        # serve() must not die silently inside its asyncio task: a failure
        # becomes _bind_error so the Remote Control panel can say what broke.
        import asyncio
        import dashboard.server as srv

        fake = object.__new__(srv.DashboardServer)
        fake._bind_error = ""
        fake._ip = "127.0.0.1"
        fake.app = object()
        fake._ssl_enabled = staticmethod(lambda: False)

        class Boom:
            def __init__(self, *a, **k):
                pass

            async def serve(self):
                raise RuntimeError("no room on the socket")

        old_server, old_report = srv.uvicorn.Server, srv.report_network_access
        old_port, old_secure = srv.PORT, srv.SECURE_PORT
        try:
            srv.uvicorn.Server = Boom
            srv.report_network_access = lambda *ports: False
            # Port 0 lets the real probe bind a free ephemeral port and close
            # it, so the test never collides with a dashboard already running.
            srv.PORT = srv.SECURE_PORT = 0
            asyncio.run(fake.serve())
        finally:
            srv.uvicorn.Server = old_server
            srv.report_network_access = old_report
            srv.PORT, srv.SECURE_PORT = old_port, old_secure
        self.assertIn("no room on the socket", fake._bind_error)


if __name__ == "__main__":
    unittest.main()
