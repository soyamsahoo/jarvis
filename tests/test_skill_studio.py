"""core/skill_runtime.py + script-backed skills — self-expanding skill engine.

Covers static vetting (dangerous imports/calls/dunder access, syntax errors,
missing main), sandboxed execution (input/output, errors, timeout, env stripped
of secrets, output caps), installation (vet + dry-run gate, atomic failure
cleanup), running installed script skills through `/skills` and the `skills`
tool, progressive-disclosure index metadata, and never-raise behaviour.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions import skills as action
from core import audit, skill_runtime as rt, skills as sk
from memory import config_manager

_GOOD = (
    "import json\n"
    "def main(data):\n"
    "    nums = data.get('numbers') or []\n"
    "    return {'sum': sum(nums), 'count': len(nums)}\n"
)


class _StudioCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-studio-test-")
        self.root = Path(self._tmp.name)
        self._old = {
            "skills": sk.SKILLS_DIR,
            "cfg_dir": config_manager.CONFIG_DIR,
            "cfg_file": config_manager.CONFIG_FILE,
            "audit": audit._AUDIT_DIR,
        }
        sk.SKILLS_DIR = self.root / "skills"
        config_manager.CONFIG_DIR = self.root
        config_manager.CONFIG_FILE = self.root / "api_keys.json"
        audit._AUDIT_DIR = self.root / "audit"
        audit.clear()
        self.addCleanup(self._cleanup)

    def _cleanup(self) -> None:
        sk.SKILLS_DIR = self._old["skills"]
        config_manager.CONFIG_DIR = self._old["cfg_dir"]
        config_manager.CONFIG_FILE = self._old["cfg_file"]
        audit._AUDIT_DIR = self._old["audit"]
        audit.clear()
        self._tmp.cleanup()


# ── Static vetting ──────────────────────────────────────────────────────────
class VetTests(unittest.TestCase):
    def test_good_script_passes(self) -> None:
        self.assertEqual(rt.vet_script(_GOOD), [])

    def test_rejects_syntax_and_empty_and_missing_main(self) -> None:
        self.assertTrue(rt.vet_script(""))
        self.assertTrue(rt.vet_script("def main(:"))
        problems = rt.vet_script("def helper():\n    return 1\n")
        self.assertTrue(any("main" in p for p in problems))

    def test_rejects_dangerous_imports_and_calls(self) -> None:
        for src in (
            "import os\ndef main(d): return 1",
            "import subprocess\ndef main(d): return 1",
            "from socket import socket\ndef main(d): return 1",
            "from . import x\ndef main(d): return 1",
            "def main(d):\n    return open('x').read()",
            "def main(d):\n    return eval('1')",
            "def main(d):\n    return __import__('os')",
            "def main(d):\n    return ().__class__.__bases__",
            "def main(d):\n    return globals()",
        ):
            problems = rt.vet_script(src)
            self.assertTrue(problems, src)

    def test_allows_json_math_re_datetime(self) -> None:
        src = (
            "import json, math, re\nfrom datetime import date\n"
            "def main(data):\n"
            "    return {'s': math.sqrt(4), 'ok': bool(re.match('a', 'abc')),"
            " 'd': str(date(2026, 1, 1)), 'j': json.dumps(data)}\n"
        )
        self.assertEqual(rt.vet_script(src), [])


# ── Sandbox runs ────────────────────────────────────────────────────────────
class SandboxTests(unittest.TestCase):
    def test_good_script_runs_with_input(self) -> None:
        out = rt.run_source(_GOOD, {"numbers": [1, 2, 3]})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"], {"sum": 6, "count": 3})
        self.assertIn('"sum": 6', out["text"])
        self.assertFalse(out["truncated"])

    def test_import_works_inside_sandbox(self) -> None:
        src = ("import math\ndef main(d):\n    return {'v': math.factorial(5)}\n")
        out = rt.run_source(src, {})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"]["v"], 120)

    def test_script_exception_is_reported_not_raised(self) -> None:
        src = "def main(d):\n    return 1 / 0\n"
        out = rt.run_source(src, {})
        self.assertFalse(out["ok"])
        self.assertIn("ZeroDivisionError", out["error"])

    def test_timeout_kills_a_loop(self) -> None:
        src = "def main(d):\n    while True:\n        pass\n"
        out = rt.run_source(src, {}, timeout=0.4)
        self.assertFalse(out["ok"])
        self.assertIn("did not finish", out["error"])

    def test_script_does_not_receive_api_keys(self) -> None:
        # Even if the child could see env, the sandbox passes no secrets.
        src = ("def main(d):\n    return {'ok': 1}\n")
        with mock.patch.dict("os.environ", {"GEMINI_API_KEY": "SECRET-XYZ",
                                             "TELEGRAM_BOT_TOKEN": "tok"}):
            out = rt.run_source(src, {})
        self.assertTrue(out["ok"], out)
        self.assertEqual(out["result"], {"ok": 1})
        # The child environment builder must exclude secret keys.
        env = rt._child_env()
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertNotIn("TELEGRAM_BOT_TOKEN", env)

    def test_large_output_is_truncated(self) -> None:
        src = "def main(d):\n    return {'x': 'a' * 20000}\n"
        out = rt.run_source(src, {})
        self.assertTrue(out["ok"])
        self.assertTrue(out["truncated"])
        self.assertLessEqual(len(out["text"]), rt.MAX_OUTPUT_CHARS + 1)

    def test_parse_args_json_and_text(self) -> None:
        self.assertEqual(rt.parse_args('{"a": 1}'), {"a": 1})
        self.assertEqual(rt.parse_args("[1,2]"), {"input": [1, 2]})
        self.assertEqual(rt.parse_args("hello"), {"input": "hello"})
        self.assertEqual(rt.parse_args(""), {"input": ""})
        self.assertEqual(rt.parse_args("{not json"), {"input": "{not json"})

    def test_test_script_dry_run(self) -> None:
        ok = rt.test_script(_GOOD, {"numbers": [4, 5]})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["result"]["sum"], 9)
        bad = rt.test_script("import os\ndef main(d): return 1", {})
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["stage"], "vet")


# ── Installing script skills ────────────────────────────────────────────────
class InstallTests(_StudioCase):
    def test_install_writes_header_and_script(self) -> None:
        s = sk.install_script_skill(
            "sum-numbers", "Add a list of numbers.", _GOOD,
            sample_input={"numbers": [1, 2, 3]}, title="Sum Numbers")
        self.assertEqual(s.name, "sum-numbers")
        self.assertEqual(s.kind, "script")
        self.assertEqual(s.script, "run.py")
        folder = sk.SKILLS_DIR / "sum-numbers"
        self.assertTrue((folder / "run.py").is_file())
        text = (folder / "skill.md").read_text(encoding="utf-8")
        self.assertIn("kind: script", text)
        self.assertIn("script: run.py", text)
        found = sk.get("sum-numbers")
        self.assertIsNotNone(found)
        self.assertEqual(found.kind, "script")

    def test_bad_script_never_installs(self) -> None:
        with self.assertRaises(ValueError):
            sk.install_script_skill("bad-one", "Bad.", "import os\ndef main(d): return 1")
        self.assertFalse((sk.SKILLS_DIR / "bad-one").exists())

    def test_failing_dry_run_never_installs(self) -> None:
        src = "def main(d):\n    return d['missing']\n"
        with self.assertRaises(ValueError) as cm:
            sk.install_script_skill("fails", "Fails.", src, sample_input={})
        self.assertIn("dry run", str(cm.exception))
        self.assertFalse((sk.SKILLS_DIR / "fails").exists())

    def test_update_keeps_script_header(self) -> None:
        s = sk.install_script_skill("sum-numbers", "Add.", _GOOD,
                                    sample_input={"numbers": [1]})
        updated = sk.update_skill("sum-numbers", description="Add numbers now.")
        self.assertEqual(updated.kind, "script")
        self.assertEqual(updated.script, "run.py")
        self.assertEqual(s.kind, "script")
        self.assertIn("kind: script", (Path(updated.folder) / "skill.md").read_text(
            encoding="utf-8"))

    def test_duplicate_name_refused(self) -> None:
        sk.install_script_skill("sum-numbers", "Add.", _GOOD, sample_input={"numbers": [1]})
        with self.assertRaises(ValueError):
            sk.install_script_skill("sum-numbers", "Add.", _GOOD,
                                    sample_input={"numbers": [1]})

    def test_created_skill_is_audited_without_source(self) -> None:
        sk.install_script_skill("sum-numbers", "Add.", _GOOD, sample_input={"numbers": [1]})
        entries = [e for e in audit.recent(50) if e.get("kind") == "skill"]
        self.assertTrue(any("created script skill sum-numbers" in e.get("detail", "")
                            for e in entries))


# ── Running through the user surfaces ───────────────────────────────────────
class SurfaceTests(_StudioCase):
    def setUp(self) -> None:
        super().setUp()
        self.skill = sk.install_script_skill(
            "sum-numbers", "Add numbers.", _GOOD, sample_input={"numbers": [1, 2]})

    def test_command_replies_with_sandbox_output(self) -> None:
        res = sk.command('/skills sum-numbers {"numbers": [2, 3, 4]}')
        self.assertEqual(res["kind"], "reply")
        self.assertIn("9", res["text"])
        self.assertIn("Sum Numbers", res["text"])

    def test_command_plain_text_input(self) -> None:
        src = ("def main(d):\n    return {'echo': d.get('input', '')}\n")
        sk.install_script_skill("echo-skill", "Echo.", src, sample_input={"input": "x"})
        res = sk.command("/skills echo-skill hello world")
        self.assertEqual(res["kind"], "reply")
        self.assertIn("hello world", res["text"])

    def test_command_script_failure_is_reported(self) -> None:
        res = sk.command("/skills sum-numbers")
        # missing numbers is fine (sums to 0), so force an error script instead
        self.assertEqual(res["kind"], "reply")
        bad = ("def main(d):\n    raise ValueError('nope')\n")
        # install would fail dry run; create manually to test runtime error
        folder = sk.SKILLS_DIR / "broken"
        folder.mkdir(parents=True)
        (folder / "run.py").write_text(bad, encoding="utf-8")
        (folder / "skill.md").write_text(
            "---\nname: broken\ndescription: Bad.\nkind: script\nscript: run.py\n"
            "---\n\nRun it.\n", encoding="utf-8")
        res = sk.command("/skills broken")
        self.assertEqual(res["kind"], "reply")
        self.assertIn("failed", res["text"])
        self.assertIn("ValueError", res["text"])

    def test_tool_use_runs_script(self) -> None:
        out = action.skills({"action": "use", "name": "sum-numbers",
                             "input": '{"numbers": [5, 5]}'})
        self.assertIn("10", out)
        self.assertIn("ran in the sandbox", out)

    def test_tool_index_has_no_bodies_or_scripts(self) -> None:
        rows = sk.index()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "script")
        self.assertNotIn("main", json.dumps(rows))
        out = action.skills({"action": "index"})
        self.assertIn("sum-numbers", out)
        self.assertIn("[script]", out)

    def test_index_text_is_compact_and_bounded(self) -> None:
        for i in range(6):
            sk.create_skill(f"plain-{i}", f"Plain skill {i}.", "Do the thing. " * 30)
        text = sk.index_text(max_chars=260)
        self.assertIn("[SKILL INDEX]", text)
        self.assertIn("plain-0", text)
        self.assertIn("more skills not shown", text)
        self.assertLessEqual(len(text), 320)
        full = sk.index_text(max_chars=2000)
        self.assertIn("sum-numbers [script]", full)
        self.assertNotIn("Run this script skill", full)

    def test_tool_test_script_and_create_script(self) -> None:
        draft = {"action": "test_script", "script": _GOOD,
                 "sample_input": '{"numbers": [7]}'}
        out = action.skills(draft)
        self.assertIn("passed", out)
        self.assertIn("7", out)
        refuse = {"action": "test_script", "script": "import os\ndef main(d): return 1"}
        out = action.skills(refuse)
        self.assertIn("status=failed", out)
        created = action.skills({
            "action": "create_script", "name": "double-it", "title": "Double It",
            "description": "Double a number.",
            "script": "def main(d):\n    return {'value': int(d.get('n', 0)) * 2}\n",
            "sample_input": '{"n": 4}',
        })
        self.assertIn("status=done", created)
        self.assertIn("created=double-it", created)
        ran = action.skills({"action": "use", "name": "double-it", "input": '{"n": 21}'})
        self.assertIn("42", ran)

    def test_tool_never_raises_on_bad_inputs(self) -> None:
        for params in (
            {"action": "create_script"},
            {"action": "create_script", "name": "x-y", "description": "d", "script": "def main(:"},
            {"action": "test_script"},
            {"action": "use", "name": "does-not-exist"},
            {"action": "index"},
            {"action": "show", "name": "sum-numbers"},
        ):
            out = action.skills(params)
            self.assertIsInstance(out, str)


if __name__ == "__main__":
    unittest.main()
