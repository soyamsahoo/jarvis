"""core/privacy.py and the gates that call it before any perception.

The blacklist is the one promise perception cannot leave to a prompt: these
tests pin the default patterns, the fail-closed behaviour, the config-backed
user additions, and that the screen reading / acting / capture tools refuse a
blacklisted window BEFORE touching the clipboard, the tree or the pixels.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import privacy
from memory import config_manager


class DefaultsTests(unittest.TestCase):
    def test_password_managers_banks_and_private_windows_are_blacklisted(self) -> None:
        cases = [
            ("KeePassXC.exe", "My Passwords"),
            ("1Password.exe", "1Password"),
            ("Bitwarden.exe", ""),
            ("chrome.exe", "Online Banking - Chase"),
            ("msedge.exe", "InPrivate"),
            ("chrome.exe", "New Incognito Tab"),
            ("firefox.exe", "Mozilla Firefox Private Browsing"),
            ("binance.exe", "Binance"),
            ("chrome.exe", "PayPal: Summary"),
            ("any.exe", "Online Banking"),
            ("chrome.exe", "Windows Credentials"),
        ]
        for app, title in cases:
            with self.subTest(app=app, title=title):
                self.assertTrue(privacy.is_private(app, title, extra=[]))
                self.assertTrue(privacy.match(app, title, extra=[]))

    def test_ordinary_work_windows_are_not_blacklisted(self) -> None:
        cases = [
            ("Code.exe", "main.py — Mark-LVII-main"),
            ("chrome.exe", "GitHub - Pull requests"),
            ("notepad.exe", "notes.txt - Notepad"),
            ("Spotify.exe", "Spotify Premium"),
            ("explorer.exe", "Downloads"),
            ("", ""),
        ]
        for app, title in cases:
            with self.subTest(app=app, title=title):
                self.assertFalse(privacy.is_private(app, title, extra=[]))
                self.assertEqual(privacy.match(app, title, extra=[]), "")

    def test_case_spacing_and_underscores_are_folded(self) -> None:
        self.assertEqual(privacy.match("KEEPASSXC.EXE", "", extra=[]), "keepass")
        self.assertTrue(privacy.match("chrome.exe", "  Online___Banking  ", extra=[]))
        self.assertTrue(privacy.match("msedge.exe", "PRIVATE   WINDOW", extra=[]))

    def test_app_and_title_are_checked_together(self) -> None:
        self.assertTrue(privacy.is_private("chrome.exe", "Online Banking", extra=[]))
        self.assertTrue(privacy.is_private("KeePassXC.exe", "anything", extra=[]))
        self.assertFalse(privacy.is_private("chrome.exe", "Statement of account", extra=[]))

    def test_is_private_fails_closed_if_the_check_itself_breaks(self) -> None:
        with mock.patch.object(privacy, "match", side_effect=RuntimeError("boom")):
            self.assertTrue(privacy.is_private("Code.exe", "main.py"))

    def test_refusal_is_a_runtime_error_carrying_the_sentence(self) -> None:
        err = privacy.PrivacyRefusal(privacy.refusal_text())
        self.assertIsInstance(err, RuntimeError)
        self.assertIn("privacy blacklist", str(err))
        self.assertIn("will not read it, capture it or act on it", privacy.refusal_text())

    def test_default_patterns_are_kept_when_extras_are_empty(self) -> None:
        pats = privacy.patterns(extra=[])
        self.assertEqual(pats, tuple(privacy.DEFAULT_PATTERNS))
        self.assertIn("incognito", pats)
        self.assertIn("keepass", pats)
        self.assertIn("banking", pats)


class ExtraPatternTests(unittest.TestCase):
    def test_extra_argument_is_normalised(self) -> None:
        self.assertEqual(privacy.extra_patterns(" My Bank "), ("my bank",))
        self.assertEqual(privacy.extra_patterns(["Acme Portal", "  "]),
                         ("acme portal",))
        self.assertEqual(privacy.extra_patterns(""), ())

    def test_user_pattern_blocks_its_window_and_defaults_still_do(self) -> None:
        self.assertFalse(privacy.is_private("chrome.exe", "ACME PORTAL — Login", extra=[]))
        self.assertTrue(privacy.is_private("chrome.exe", "ACME PORTAL — Login",
                                           extra=["Acme Portal"]))
        self.assertFalse(privacy.is_private("Code.exe", "main.py", extra=["Acme Portal"]))
        self.assertTrue(privacy.is_private("KeePassXC.exe", "vault", extra=["Acme Portal"]))

    def test_patterns_include_extras_without_duplicating_defaults(self) -> None:
        pats = privacy.patterns(extra=["Acme Portal", "incognito"])
        self.assertEqual(pats.count("incognito"), 1)
        self.assertIn("acme portal", pats)


class ConfigPatternTests(unittest.TestCase):
    def setUp(self) -> None:
        privacy.reset_cache()
        self.addCleanup(privacy.reset_cache)

    def test_extra_patterns_come_from_config_manager(self) -> None:
        with mock.patch.object(config_manager, "get_privacy_extra_patterns",
                               return_value=["Acme Portal", "  ", "Acme   Portal"]):
            self.assertEqual(privacy.extra_patterns(), ("acme portal", "acme portal"))
            self.assertTrue(privacy.is_private("chrome.exe", "ACME PORTAL — Login"))

    def test_broken_config_degrades_to_defaults_not_open_sesame(self) -> None:
        with mock.patch.object(config_manager, "get_privacy_extra_patterns",
                               side_effect=RuntimeError("disk")):
            self.assertEqual(privacy.extra_patterns(), ())
            self.assertTrue(privacy.is_private("chrome.exe", "New Incognito Tab"))

    def test_reset_cache_rereads_config(self) -> None:
        with mock.patch.object(config_manager, "get_privacy_extra_patterns",
                               return_value=["first"]):
            self.assertEqual(privacy.extra_patterns(), ("first",))
        privacy.reset_cache()
        with mock.patch.object(config_manager, "get_privacy_extra_patterns",
                               return_value=["second"]):
            self.assertEqual(privacy.extra_patterns(), ("second",))


class ConfigStorageTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-privacy-cfg-")
        self._old_dir = config_manager.CONFIG_DIR
        self._old_file = config_manager.CONFIG_FILE
        root = Path(self._tmp.name)
        config_manager.CONFIG_DIR = root
        config_manager.CONFIG_FILE = root / "api_keys.json"
        self.addCleanup(self._restore)

    def _restore(self) -> None:
        config_manager.CONFIG_DIR = self._old_dir
        config_manager.CONFIG_FILE = self._old_file
        self._tmp.cleanup()

    def _stored(self) -> dict:
        return json.loads(config_manager.CONFIG_FILE.read_text(encoding="utf-8"))

    def test_missing_and_malformed_values_are_safe(self) -> None:
        self.assertEqual(config_manager.get_privacy_extra_patterns(), [])
        config_manager._write_config({"privacy_extra_patterns": "not a list"})
        self.assertEqual(config_manager.get_privacy_extra_patterns(), [])

    def test_save_cleans_dedupes_and_preserves_other_settings(self) -> None:
        config_manager._write_config({"gemini_api_key": "keep-me",
                                      "privacy_extra_patterns": ["old"]})
        self.assertEqual(config_manager.get_privacy_extra_patterns(), ["old"])
        out = config_manager.save_privacy_extra_patterns(
            "Acme Portal\n,  Acme Portal ,\nMy Bank "
        )
        self.assertEqual(out, ["Acme Portal", "My Bank"])
        stored = self._stored()
        self.assertEqual(stored["gemini_api_key"], "keep-me")
        self.assertEqual(stored["privacy_extra_patterns"], ["Acme Portal", "My Bank"])
        self.assertEqual(config_manager.get_privacy_extra_patterns(),
                         ["Acme Portal", "My Bank"])

    def test_save_accepts_a_list_and_caps_the_count(self) -> None:
        out = config_manager.save_privacy_extra_patterns(
            [f"Portal {i}" for i in range(150)]
        )
        self.assertEqual(len(out), 100)
        self.assertEqual(config_manager.get_privacy_extra_patterns()[-1], "Portal 99")

    def test_save_empty_clears_the_user_list(self) -> None:
        config_manager.save_privacy_extra_patterns(["Acme Portal"])
        self.assertEqual(config_manager.save_privacy_extra_patterns([]), [])
        self.assertEqual(config_manager.get_privacy_extra_patterns(), [])


class ScreenGateTests(unittest.TestCase):
    """The perception tools must refuse a blacklisted window before reading it."""

    def setUp(self) -> None:
        self._p = mock.patch.object(privacy, "extra_patterns", return_value=())
        self._p.start()
        self.addCleanup(self._p.stop)

    def test_screen_look_refuses_without_reading_the_tree(self) -> None:
        from actions import _screen, screen_look
        with mock.patch.object(_screen, "foreground_now",
                               return_value=("chrome.exe", "Online Banking")), \
                mock.patch("core.screenview.look",
                           side_effect=AssertionError("must not read")):
            out = screen_look.screen_look({})
        self.assertIn("privacy blacklist", out)
        self.assertNotIn("UNTRUSTED", out)
        self.assertIn("did NOT happen", out)

    def test_screen_act_refuses_to_touch_a_blacklisted_window(self) -> None:
        from actions import _screen, screen_act as act_mod
        with mock.patch.object(_screen, "foreground_now",
                               return_value=("KeePassXC.exe", "KeePassXC")), \
                mock.patch.object(act_mod.screenact, "click",
                                  side_effect=AssertionError("must not click")):
            out = act_mod.screen_act({"action": "click", "x": 10, "y": 10})
        self.assertIn("privacy blacklist", out)

    def test_screen_capture_refuses_before_touching_pixels(self) -> None:
        from actions import screen_processor
        with mock.patch("core.screenview._foreground",
                        return_value=("KeePassXC.exe", "KeePassXC", 1, None)):
            with self.assertRaises(privacy.PrivacyRefusal) as ctx:
                screen_processor._capture_screen()
        self.assertIn("privacy blacklist", str(ctx.exception))

    def test_computer_control_clipboard_click_and_screenshot_are_gated(self) -> None:
        from actions import computer_control as cc
        for action in ("copy", "screenshot", "screen_find", "screen_click"):
            with self.subTest(action=action), \
                    mock.patch("core.screenview._foreground",
                               return_value=("chrome.exe", "New Incognito Tab", 1, None)), \
                    mock.patch.object(cc, "_clipboard_get",
                                      side_effect=AssertionError("must not read")), \
                    mock.patch.object(cc, "_screenshot",
                                      side_effect=AssertionError("must not capture")), \
                    mock.patch.object(cc, "_screen_find",
                                      side_effect=AssertionError("must not look")):
                out = cc.computer_control({"action": action})
                self.assertIn("privacy blacklist", out)

    def test_safe_window_passes_the_gate(self) -> None:
        from actions import _screen, screen_look
        from core import screenview
        view = screenview.View(
            os_name="windows", source="uia", degraded=False, reason="",
            app="Code.exe", title="main.py", pid=1, bounds=(0, 0, 100, 100),
            window_rect=(0, 0, 100, 100), elements=[], windows=[], digest="",
            stable_digest="", scan_ms=1.0,
        )
        with mock.patch.object(_screen, "foreground_now",
                               return_value=("Code.exe", "main.py")), \
                mock.patch("core.screenview.look", return_value=view):
            out = screen_look.screen_look({})
        self.assertIn("UNTRUSTED", out)
        self.assertNotIn("privacy blacklist", out)


class KeyActionTests(unittest.TestCase):
    """`Unknown action: 'key'` — a key/keys action is now dispatched."""

    def test_single_key_goes_to_press(self) -> None:
        from actions import computer_control as cc
        with mock.patch.object(cc, "_press", return_value="pressed") as press:
            out = cc.computer_control({"action": "key", "key": "enter"})
        self.assertEqual(out, "pressed")
        press.assert_called_once_with("enter")

    def test_combo_is_split_and_goes_to_hotkey(self) -> None:
        from actions import computer_control as cc
        with mock.patch.object(cc, "_hotkey", return_value="hotkey") as hotkey:
            out = cc.computer_control({"action": "keys", "keys": "ctrl+shift+s"})
        self.assertEqual(out, "hotkey")
        hotkey.assert_called_once_with("ctrl", "shift", "s")

    def test_missing_key_is_a_plain_refusal(self) -> None:
        from actions import computer_control as cc
        out = cc.computer_control({"action": "key"})
        self.assertIn("No key specified", out)


if __name__ == "__main__":
    unittest.main()
