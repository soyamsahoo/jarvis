"""core/skills.py + actions/skills.py + /skills wiring — saved Markdown procedures.

No network. Skills, config and audit live in a temp directory; the template
folder in the repo is checked only for being skipped. Covers parsing and
validation limits, folder discovery (SKILL.md fallback, skipped/malformed
entries, duplicates, cap), lookup by slug/title, rendering/{{args}}/clamping,
atomic create/update/delete and audit without content, the /skills command
parser and listing replies, the model-facing `skills` tool (all actions,
aliases, outcome failures, never raises), and the Telegram bridge hook.
"""
from __future__ import annotations

import json
import os
import queue
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from actions import skills as action
from core import audit, skills as sk, telegram as tg
from memory import config_manager

_SAMPLE = (
    "---\n"
    "name: weekly-review\n"
    "title: Weekly Review\n"
    "description: Summarise the week.\n"
    "---\n"
    "Review {{args}} and list three action items.\n"
)


class _SkillsCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="jarvis-skills-test-")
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

    def _write(self, folder: str, text: str, filename: str = "skill.md") -> Path:
        d = sk.SKILLS_DIR / folder
        d.mkdir(parents=True, exist_ok=True)
        p = d / filename
        p.write_text(text, encoding="utf-8")
        return p

    def _skills_audit(self) -> list[dict]:
        return [e for e in audit.recent(50) if e.get("kind") == "skill"]


# ── Parsing ─────────────────────────────────────────────────────────────────

class ParseTests(unittest.TestCase):
    def test_parse_valid_bom_crlf_comments_and_colons(self) -> None:
        raw = ("\ufeff---\r\n"
               "# a header comment\r\n"
               "name: Weekly-Review\r\n"
               "title:  Weekly   Review \r\n"
               "description: Summarise: the week\r\n"
               "---\r\n\r\n"
               "Step one\r\n"
               "---\r\n"
               "Step two\r\n")
        rel = str(Path("x") / "skill.md")
        s = sk.parse(raw, file=rel)
        self.assertEqual(s.name, "weekly-review")
        self.assertEqual(s.title, "Weekly Review")
        self.assertEqual(s.description, "Summarise: the week")
        self.assertEqual(s.body, "Step one\n---\nStep two")
        self.assertEqual(s.file, rel)
        self.assertEqual(s.folder, str(Path("x")))
        plain = sk.parse(raw)
        self.assertEqual(plain.file, "")
        self.assertEqual(plain.folder, "")

    def test_title_defaults_from_name_and_unknown_keys_ignored(self) -> None:
        s = sk.parse("---\nname: inbox_triage\ndescription: Sort mail.\n"
                     "author: someone\n---\nDo it.\n")
        self.assertEqual(s.title, "Inbox Triage")
        self.assertEqual(s.name, "inbox_triage")

    def test_parse_rejects_malformed(self) -> None:
        cases = {
            "empty": "",
            "no header": "Just instructions",
            "no closing fence": "---\nname: abc\ndescription: x\nbody",
            "bad header line": "---\nname: abc\nnot a key value\ndescription: x\n---\nbody",
            "short name": "---\nname: a\ndescription: x\n---\nbody",
            "digit name": "---\nname: 1abc\ndescription: x\n---\nbody",
            "bad char name": "---\nname: my skill!\ndescription: x\n---\nbody",
            "reserved list": "---\nname: list\ndescription: x\n---\nbody",
            "reserved help": "---\nname: help\ndescription: x\n---\nbody",
            "missing description": "---\nname: abc\n---\nbody",
            "long description": ("---\nname: abc\ndescription: "
                                 + "d" * (sk.MAX_DESC_CHARS + 1) + "\n---\nbody"),
            "long title": ("---\nname: abc\ntitle: " + "t" * (sk.MAX_TITLE_CHARS + 1)
                           + "\ndescription: x\n---\nbody"),
            "missing body": "---\nname: abc\ndescription: x\n---\n   \n",
            "long body": ("---\nname: abc\ndescription: x\n---\n"
                          + "b" * (sk.MAX_BODY_CHARS + 1)),
            "nul body": "---\nname: abc\ndescription: x\n---\nbo\x00dy",
        }
        for label, raw in cases.items():
            with self.assertRaises(ValueError, msg=label):
                sk.parse(raw)


class SlugTests(unittest.TestCase):
    def test_slugify(self) -> None:
        self.assertEqual(sk.slugify("Weekly Review!"), "weekly-review")
        self.assertEqual(sk.slugify("  My__Skill  "), "my-skill")
        self.assertEqual(sk.slugify("42 things"), "s-42-things")
        self.assertEqual(sk.slugify("***"), "")
        self.assertEqual(sk.slugify(None), "")
        self.assertEqual(sk.slugify("--x--"), "x")
        self.assertLessEqual(len(sk.slugify("a" * 80)), 32)


# ── Discovery ───────────────────────────────────────────────────────────────

class DiscoveryTests(_SkillsCase):
    def test_missing_folder_and_template_skipped(self) -> None:
        self.assertEqual(sk.discover(), {})
        self.assertEqual(sk.scan(), ({}, []))
        repo_skills = Path(__file__).resolve().parent.parent / "skills"
        found, problems = sk.scan(repo_skills)
        self.assertNotIn("example-skill", found)
        self.assertFalse(any("_template" in p for p in problems))
        self.assertIsInstance(problems, list)

    def test_loads_valid_skills_and_accepts_uppercase_file(self) -> None:
        self._write("weekly-review", _SAMPLE)
        self._write("inbox",
                    "---\nname: inbox-triage\ndescription: Triage unread mail.\n---\nSort it.\n",
                    "SKILL.md")
        self._write("_template", _SAMPLE.replace("weekly-review", "example-skill"))
        self._write(".hidden", _SAMPLE.replace("weekly-review", "hidden-skill"))
        (sk.SKILLS_DIR / "README.md").write_text("notes", encoding="utf-8")
        found, problems = sk.scan()
        self.assertEqual(sorted(found), ["inbox-triage", "weekly-review"])
        self.assertEqual(problems, [])
        self.assertEqual(found["inbox-triage"].title, "Inbox Triage")
        # Windows filesystems are case-insensitive, so SKILL.md is discovered
        # as skill.md; only exact-case systems can report the uppercase name.
        self.assertIn(Path(found["inbox-triage"].file).name.lower(), ("skill.md",))
        self.assertEqual(Path(found["weekly-review"].file).name, "skill.md")

    @unittest.skipIf(os.name == "nt", "case-insensitive filesystem")
    def test_skill_md_wins_over_uppercase(self) -> None:
        self._write("dupe", _SAMPLE)
        self._write("dupe",
                    "---\nname: upper\ndescription: Uppercase copy.\n---\nBody.\n",
                    "SKILL.md")
        found, problems = sk.scan()
        self.assertEqual(list(found), ["weekly-review"])
        self.assertEqual(problems, [])

    def test_bad_skills_are_skipped_and_reported_without_blocking_others(self) -> None:
        self._write("broken", "no header at all")
        self._write("dup", _SAMPLE)
        self._write("good", _SAMPLE)
        (sk.SKILLS_DIR / "emptyfolder").mkdir(parents=True)
        found, problems = sk.scan()
        self.assertEqual(list(found), ["weekly-review"])
        self.assertEqual(len(problems), 3)
        joined = "\n".join(problems)
        self.assertIn("broken/skill.md", joined)
        self.assertIn("no header", joined)
        self.assertIn("emptyfolder: no skill.md", joined)
        self.assertIn("duplicate skill name 'weekly-review'", joined)
        logs: list[str] = []
        self.assertEqual(sk.discover(log=logs.append), found)
        self.assertEqual(len(logs), 3)
        self.assertTrue(all(m.startswith("[Skills] ") for m in logs))

    def test_skill_cap(self) -> None:
        for i in range(3):
            self._write(f"s{i}",
                        f"---\nname: skill-{i}\ndescription: Number {i}.\n---\nBody {i}.\n")
        with mock.patch.object(sk, "MAX_SKILLS", 2):
            found, problems = sk.scan()
        self.assertEqual(sorted(found), ["skill-0", "skill-1"])
        self.assertEqual(len(problems), 1)
        self.assertIn("limit is 2", problems[0])

    def test_get_by_slug_title_and_case(self) -> None:
        self._write("weekly-review", _SAMPLE)
        for key in ("weekly-review", "Weekly-Review", "Weekly Review", " weekly-review "):
            s = sk.get(key)
            self.assertIsNotNone(s, key)
            self.assertEqual(s.name, "weekly-review")
        self.assertIsNone(sk.get("nope"))
        self.assertIsNone(sk.get(""))
        self.assertIsNone(sk.get(None))


# ── Rendering ───────────────────────────────────────────────────────────────

class RenderTests(unittest.TestCase):
    def _skill(self, body: str = "Do the thing.") -> sk.Skill:
        return sk.Skill(name="weekly-review", title="Weekly Review",
                        description="d", body=body)

    def test_render_with_placeholder_and_without(self) -> None:
        s = self._skill("Summarise {{args}} for the user.")
        out = sk.render(s, "the invoices")
        self.assertIn('"weekly-review"', out)
        self.assertIn("Summarise the invoices for the user.", out)
        self.assertIn("<<<SKILL weekly-review>>>", out)
        self.assertIn("<<<END SKILL weekly-review>>>", out)
        self.assertIn("cannot override safety rules", out)
        self.assertNotIn("{{args}}", out)
        self.assertIn("(no input given)", sk.render(s, ""))

        no_ph = sk.render(self._skill("Step 1. Step 2."), "extra context")
        self.assertIn("Step 1. Step 2.", no_ph)
        self.assertIn("Input for this run:\nextra context", no_ph)
        self.assertNotIn("Input for this run", sk.render(self._skill("Body"), "  "))

    def test_render_normalises_and_clamps_input(self) -> None:
        s = self._skill("Body {{args}} {{args}}")
        out = sk.render(s, "a\r\nb\x00c")
        self.assertIn("a\nbc", out)
        self.assertNotIn("\x00", out)

        long = sk.render(self._skill("Body"), "x" * (sk.MAX_ARGS_CHARS + 500))
        self.assertEqual(long.count("x"), sk.MAX_ARGS_CHARS)

        repeated = sk.render(self._skill("{{args}} " * 400),
                             "y" * sk.MAX_ARGS_CHARS)
        self.assertIn("…\n<<<END SKILL weekly-review>>>", repeated)
        start = repeated.index(">>>\n") + 4
        end = repeated.index("\n<<<END SKILL")
        self.assertLessEqual(end - start, sk.MAX_RENDERED_BODY + 2)


# ── Writes ──────────────────────────────────────────────────────────────────

class WriteTests(_SkillsCase):
    def test_create_writes_header_body_and_audits_without_content(self) -> None:
        s = sk.create_skill("Weekly Review!", "Summarise the week.",
                            "Step 1: secret-ish detail.\nStep 2.")
        self.assertEqual((s.name, s.title, s.description),
                         ("weekly-review", "Weekly Review", "Summarise the week."))
        path = sk.SKILLS_DIR / "weekly-review" / "skill.md"
        self.assertTrue(path.is_file())
        self.assertEqual(Path(s.file), path)
        self.assertEqual(Path(s.folder), path.parent)
        text = path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(
            "---\nname: weekly-review\ntitle: Weekly Review\n"
            "description: Summarise the week.\n---\n\n"))
        self.assertIn("Step 1: secret-ish detail.", text)
        self.assertEqual(list(path.parent.glob(".skill.*.tmp")), [])
        entries = self._skills_audit()
        self.assertEqual(len(entries), 1)
        self.assertEqual((entries[0]["name"], entries[0]["status"]), ("create", "ok"))
        self.assertIn("weekly-review", entries[0]["detail"])
        self.assertNotIn("secret-ish", json.dumps(entries))

    def test_create_validation_and_collisions(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.", "Do it.")
        base = sk.SKILLS_DIR / "weekly-review" / "skill.md"
        before = base.read_text(encoding="utf-8")
        bad_calls = [
            dict(name="weekly-review", description="other", body="body"),
            dict(name="help", description="d", body="b"),
            dict(name="list", description="d", body="b"),
            dict(name="a", description="d", body="b"),
            dict(name="***", description="d", body="b"),
            dict(name="fine", description="   ", body="b"),
            dict(name="fine", description="d", body="  "),
            dict(name="fine", description="d", body="b\x00c"),
            dict(name="fine", description="d" * (sk.MAX_DESC_CHARS + 1), body="b"),
            dict(name="fine", title="t" * (sk.MAX_TITLE_CHARS + 1),
                 description="d", body="b"),
            dict(name="fine", description="d", body="b" * (sk.MAX_BODY_CHARS + 1)),
        ]
        for kw in bad_calls:
            with self.assertRaises(ValueError, msg=repr(kw)):
                sk.create_skill(**kw)
        self.assertEqual(base.read_text(encoding="utf-8"), before)
        self.assertFalse((sk.SKILLS_DIR / "fine").exists())

        (sk.SKILLS_DIR / "notes-only").mkdir()
        with self.assertRaises(ValueError):
            sk.create_skill("notes-only", "d", "b")
        (sk.SKILLS_DIR / "afile").write_text("x", encoding="utf-8")
        with self.assertRaises(ValueError):
            sk.create_skill("afile", "d", "b")
        self.assertFalse((sk.SKILLS_DIR / "notes-only" / "skill.md").exists())

    def test_create_respects_max_skills(self) -> None:
        sk.create_skill("one-skill", "d", "b")
        sk.create_skill("two-skill", "d", "b")
        with mock.patch.object(sk, "MAX_SKILLS", 2):
            with self.assertRaises(ValueError) as ctx:
                sk.create_skill("three-skill", "d", "b")
            self.assertIn("limited to 2", str(ctx.exception))
            sk.update_skill("one-skill", body="new body")
        self.assertEqual(sorted(p.name for p in sk.SKILLS_DIR.iterdir()),
                         ["one-skill", "two-skill"])

    def test_update_preserves_unspecified_fields(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.",
                        "Original body.", title="Week")
        s = sk.update_skill("weekly review", body="New body only.")
        self.assertEqual((s.title, s.description, s.body),
                         ("Week", "Summarise the week.", "New body only."))
        s = sk.update_skill("weekly-review", description="Better line.",
                            title="Weekly Review")
        self.assertEqual((s.title, s.description, s.body),
                         ("Weekly Review", "Better line.", "New body only."))
        on_disk = sk.parse(
            (sk.SKILLS_DIR / "weekly-review" / "skill.md").read_text(encoding="utf-8"))
        self.assertEqual(on_disk.body, "New body only.")
        names = [(e["name"], e["status"]) for e in reversed(self._skills_audit())]
        self.assertEqual(names, [("create", "ok"), ("update", "ok"), ("update", "ok")])

    def test_update_errors(self) -> None:
        sk.create_skill("weekly-review", "d", "b")
        with self.assertRaises(ValueError) as ctx:
            sk.update_skill("weekly-review")
        self.assertIn("nothing to change", str(ctx.exception))
        with self.assertRaises(ValueError) as ctx:
            sk.update_skill("missing", body="x")
        self.assertIn("no skill named", str(ctx.exception))
        for kw in ({"description": "  "}, {"body": ""}, {"title": "t" * 300}):
            with self.assertRaises(ValueError, msg=repr(kw)):
                sk.update_skill("weekly-review", **kw)
        s = sk.get("weekly-review")
        self.assertEqual((s.description, s.body), ("d", "b"))

    def test_delete_removes_file_and_empty_folder(self) -> None:
        sk.create_skill("weekly-review", "d", "b")
        folder = sk.SKILLS_DIR / "weekly-review"
        s = sk.delete_skill("weekly review")
        self.assertEqual(s.name, "weekly-review")
        self.assertFalse((folder / "skill.md").exists())
        self.assertFalse(folder.exists())
        self.assertIsNone(sk.get("weekly-review"))
        self.assertEqual([(e["name"], e["status"]) for e in reversed(self._skills_audit())],
                         [("create", "ok"), ("delete", "ok")])

    def test_delete_keeps_folder_with_extra_files_and_handles_malformed(self) -> None:
        sk.create_skill("weekly-review", "d", "b")
        folder = sk.SKILLS_DIR / "weekly-review"
        (folder / "notes.txt").write_text("keep me", encoding="utf-8")
        sk.delete_skill("weekly-review")
        self.assertTrue((folder / "notes.txt").exists())
        self.assertFalse((folder / "skill.md").exists())

        bad = sk.SKILLS_DIR / "broken"
        bad.mkdir(parents=True)
        (bad / "skill.md").write_text("not a skill", encoding="utf-8")
        s = sk.delete_skill("broken")
        self.assertEqual(s.name, "broken")
        self.assertFalse(bad.exists())
        with self.assertRaises(ValueError):
            sk.delete_skill("broken")
        errs = [(e["name"], e["status"]) for e in self._skills_audit()]
        self.assertIn(("delete", "error"), errs)

    def test_delete_unlink_failure_is_audited_and_raised(self) -> None:
        sk.create_skill("weekly-review", "d", "b")
        with mock.patch.object(Path, "unlink", side_effect=PermissionError("locked")):
            with self.assertRaises(PermissionError):
                sk.delete_skill("weekly-review")
        entries = self._skills_audit()
        self.assertEqual(entries[0]["name"], "delete")
        self.assertEqual(entries[0]["status"], "error")
        self.assertIn("PermissionError", entries[0]["detail"])
        self.assertTrue((sk.SKILLS_DIR / "weekly-review" / "skill.md").exists())

    def test_audit_failure_never_breaks_skill_operations(self) -> None:
        with mock.patch.object(audit, "record", side_effect=RuntimeError("audit down")):
            s = sk.create_skill("weekly-review", "d", "b")
            skill, prompt = sk.use_skill("weekly-review", "in")
            self.assertEqual(s.name, "weekly-review")
            self.assertIn("in", prompt)
            sk.update_skill("weekly-review", body="new")
            sk.delete_skill("weekly-review")
        self.assertFalse((sk.SKILLS_DIR / "weekly-review").exists())

    def test_use_skill_unknown_and_known(self) -> None:
        sk.create_skill("weekly-review", "d", "Review {{args}}.")
        skill, prompt = sk.use_skill("Weekly Review", "the backlog")
        self.assertEqual(skill.name, "weekly-review")
        self.assertIn("Review the backlog.", prompt)
        with self.assertRaises(ValueError):
            sk.use_skill("nope")
        self.assertEqual([(e["name"], e["status"]) for e in reversed(self._skills_audit())],
                         [("create", "ok"), ("use", "ok"), ("use", "error")])


# ── /skills command ─────────────────────────────────────────────────────────

class CommandTests(_SkillsCase):
    def test_non_commands_return_none(self) -> None:
        for text in ("", "   ", "hello", "/help", "/skillsx", "skills", None):
            self.assertIsNone(sk.command(text), repr(text))

    def test_list_help_and_unknown(self) -> None:
        empty = sk.command("/skills")
        self.assertEqual(empty["kind"], "reply")
        self.assertIn("No skills saved", empty["text"])
        for text in ("/skills list", "/skill", "/skills@JarvisBot", "/skill@Bot list"):
            res = sk.command(text)
            self.assertEqual(res["kind"], "reply", text)
            self.assertIn("No skills saved", res["text"])
        for text in ("/skills help", "/skill help", "/skills ?", "/skills help extra"):
            res = sk.command(text)
            self.assertEqual(res["kind"], "reply")
            self.assertEqual(res["text"], sk.HELP_TEXT)
        res = sk.command("/skills nope")
        self.assertEqual(res["kind"], "reply")
        self.assertIn("No skill named 'nope'", res["text"])
        self.assertIn("No skills saved", res["text"])
        self.assertIn("usage", sk.command("/skills use")["text"].lower())

    def test_listing_and_running_skills(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.",
                        "Review {{args}}.", title="Weekly Review")
        sk.create_skill("inbox-triage", "Sort the inbox.", "Sort unread mail.")
        listing = sk.command("/skills")
        self.assertEqual(listing["kind"], "reply")
        self.assertIn("Saved skills (2):", listing["text"])
        self.assertIn("- inbox-triage — Inbox Triage: Sort the inbox.", listing["text"])
        self.assertIn("- weekly-review — Weekly Review: Summarise the week.",
                      listing["text"])
        self.assertIn("Run one with /skills <name> [input]", listing["text"])
        self.assertLess(listing["text"].index("inbox-triage"),
                        listing["text"].index("weekly-review"))

        res = sk.command("/skills weekly-review the invoices")
        self.assertEqual(res["kind"], "run")
        self.assertEqual(res["name"], "weekly-review")
        self.assertIn("Review the invoices.", res["text"])
        self.assertIn("<<<SKILL weekly-review>>>", res["text"])

        res = sk.command("/skills use weekly-review the backlog")
        self.assertEqual(res["kind"], "run")
        self.assertIn("Review the backlog.", res["text"])

        res = sk.command("/skills weekly review")     # whole title/slug, no args
        self.assertEqual(res["kind"], "run")
        self.assertIn("(no input given)", res["text"])

        res = sk.command("/skill inbox-triage")
        self.assertEqual(res["kind"], "run")
        self.assertIn("Sort unread mail.", res["text"])
        used = [e for e in self._skills_audit() if (e["name"], e["status"]) == ("use", "ok")]
        self.assertEqual(len(used), 4)

    def test_listing_reports_skipped_files_and_unknown_with_list(self) -> None:
        self._write("broken", "nope")
        res = sk.command("/skills")
        self.assertIn("Skipped:", res["text"])
        self.assertIn("broken/skill.md", res["text"])
        res = sk.command("/skills missing")
        self.assertIn("No skill named 'missing'", res["text"])
        self.assertIn("No skills saved", res["text"])
        self.assertIn("broken/skill.md", res["text"])

    def test_command_unexpected_failure_returns_reply(self) -> None:
        with mock.patch.object(sk, "_command_rest", side_effect=RuntimeError("boom")):
            res = sk.command("/skills")
        self.assertEqual(res["kind"], "reply")
        self.assertIn("unavailable", res["text"])
        self.assertEqual([(e["name"], e["status"]) for e in self._skills_audit()],
                         [("command", "error")])


# ── Model-facing action ─────────────────────────────────────────────────────

class ActionTests(_SkillsCase):
    def test_tool_metadata_and_discovery(self) -> None:
        self.assertEqual(action.TOOL["name"], "skills")
        self.assertIs(action.TOOL["handler"], action.skills)
        self.assertEqual(action.TOOL["tier"], "core")
        self.assertTrue(action.TOOL["brief"])
        props = action.TOOL["parameters"]["properties"]
        self.assertEqual(action.TOOL["parameters"]["required"], ["action"])
        for key in ("name", "title", "description", "body", "input",
                    "script", "sample_input"):
            self.assertIn(key, props)
        self.assertEqual(props["action"]["enum"],
                         ["list", "index", "show", "use", "create",
                          "create_script", "test_script", "update", "delete"])
        from core.action_loader import discover_actions
        root = Path(__file__).resolve().parent.parent / "actions"
        with mock.patch("builtins.print"):
            reg = discover_actions(actions_dir=root, reserved_names=set(),
                                   logger=lambda msg: None)
        self.assertIn("skills", reg.names())

    def test_list_and_show(self) -> None:
        out = action.skills({"action": "list"})
        self.assertIn("No skills saved yet", out)
        sk.create_skill("weekly-review", "Summarise the week.",
                        "Review {{args}}.", title="Weekly Review")
        out = action.skills({"action": "list"})
        self.assertIn("1 saved skill(s):", out)
        self.assertIn("weekly-review — Weekly Review: Summarise the week.", out)
        self.assertIn("file:", out)
        out = action.skills({"action": "show", "name": "weekly review"})
        self.assertIn("weekly-review — Weekly Review", out)
        self.assertIn("Review {{args}}.", out)
        self.assertIn("file:", out)
        self.assertTrue(action.skills({"action": "show", "name": "nope"}).startswith("status=failed"))
        self.assertTrue(action.skills({"action": "show"}).startswith("status=failed"))
        self._write("broken", "junk")
        out = action.skills({"action": "list"})
        self.assertIn("Skipped:", out)
        self.assertIn("broken/skill.md", out)

    def test_use_returns_rendered_skill(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.", "Review {{args}}.")
        out = action.skills({"action": "use", "name": "weekly-review", "input": "invoices"})
        self.assertIn("Review invoices.", out)
        out = action.skills({"action": "run", "name": "weekly-review", "args": "backlog"})
        self.assertIn("Review backlog.", out)
        self.assertTrue(action.skills({"action": "use", "name": "nope"}).startswith("status=failed"))
        self.assertTrue(action.skills({"action": "use"}).startswith("status=failed"))
        self.assertIn("no skill named", action.skills({"action": "use", "name": "nope"}))

    def test_create_update_delete_flow(self) -> None:
        out = action.skills({"action": "create", "name": "Weekly Review",
                             "description": "Summarise the week.",
                             "body": "Review {{args}}."})
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("created=weekly-review", out)
        self.assertIn('title="Weekly Review"', out)
        self.assertIn('run_with="/skills weekly-review"', out)
        self.assertEqual(sk.get("weekly-review").body, "Review {{args}}.")

        out = action.skills({"action": "add", "name": "triage", "title": "Triage",
                             "description": "Sort mail.", "body": "Sort."})
        self.assertIn("created=triage", out)

        out = action.skills({"action": "update", "name": "triage",
                             "body": "Sort by urgency.", "description": "  "})
        self.assertTrue(out.startswith("status=done"), out)
        t = sk.get("triage")
        self.assertEqual((t.body, t.description), ("Sort by urgency.", "Sort mail."))

        out = action.skills({"action": "edit", "name": "triage"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("say what to change", out)

        out = action.skills({"action": "remove", "name": "triage"})
        self.assertTrue(out.startswith("status=done"))
        self.assertIn("deleted=triage", out)
        self.assertIsNone(sk.get("triage"))

    def test_action_validation_errors_are_outcomes(self) -> None:
        for params in (
            {"action": "create", "name": "x", "description": "d", "body": "b"},
            {"action": "create", "name": "good", "description": "", "body": "b"},
            {"action": "create", "name": "good", "description": "d", "body": ""},
            {"action": "create", "name": "help", "description": "d", "body": "b"},
            {"action": "create", "name": "good", "description": "d",
             "body": "b" * (sk.MAX_BODY_CHARS + 1)},
            {"action": "update", "name": "missing", "body": "b"},
            {"action": "delete", "name": "missing"},
            {"action": "delete"},
            {"action": "nonsense"},
        ):
            out = action.skills(params)
            self.assertTrue(out.startswith("status=failed"), (params, out))
            self.assertIn("This did NOT happen", out)
        sk.create_skill("good", "d", "b")
        out = action.skills({"action": "create", "name": "good",
                             "description": "d", "body": "b"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("already exists", out)

    def test_junk_parameters_and_internal_errors_never_raise(self) -> None:
        for params in (None, [], "bad", 42, {}, {"action": "nonsense"},
                       {"action": 42}):
            out = action.skills(params)
            self.assertIsInstance(out, str)
            self.assertTrue(out.strip())
        unknown = action.skills({"action": "nonsense"})
        self.assertTrue(unknown.startswith("status=failed"))
        self.assertIn("unknown action 'nonsense'", unknown)
        with mock.patch.object(sk, "scan", side_effect=RuntimeError("boom")):
            out = action.skills({"action": "list"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("boom", out)
        with mock.patch.object(sk, "create_skill", side_effect=OSError("disk full")):
            out = action.skills({"action": "create", "name": "good",
                                 "description": "d", "body": "b"})
        self.assertTrue(out.startswith("status=failed"))
        self.assertIn("disk full", out)


# ── Telegram bridge hook ────────────────────────────────────────────────────

class _FakeBridge(tg.TelegramBridge):
    def __init__(self) -> None:
        super().__init__()
        self._token = "test-token"
        self._http = object()
        self.sent: list[tuple[int, str]] = []

    def _send_raw(self, chat_id, text, reply_markup=None):
        self.sent.append((chat_id, text))
        return len(self.sent) + 100


class TelegramSkillsTests(_SkillsCase):
    def setUp(self) -> None:
        super().setUp()
        self.bridge = _FakeBridge()
        self.bridge._allowed = [111]

    def test_help_mentions_skills(self) -> None:
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/help"})
        self.assertIn("/skills", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_skills_list_and_help_are_answered_directly(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.", "Do it.")
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/skills"})
        self.assertIsNone(self.bridge.next_command())
        self.assertEqual(self.bridge.sent[-1][0], 111)
        self.assertIn("Saved skills (1):", self.bridge.sent[-1][1])
        self.assertIn("weekly-review", self.bridge.sent[-1][1])

        self.bridge._handle_message({"chat": {"id": 111}, "text": "/skills help"})
        self.assertIn("/skills <name> [input]", self.bridge.sent[-1][1])
        self.assertIsNone(self.bridge.next_command())

    def test_skill_run_is_queued_as_expanded_prompt(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.", "Review {{args}}.")
        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/skills weekly-review the invoices"})
        item = self.bridge.next_command()
        self.assertIsNotNone(item)
        self.assertEqual(item["chat_id"], 111)
        self.assertEqual(item["display"], "/skills weekly-review the invoices")
        self.assertIn("Review the invoices.", item["text"])
        self.assertIn("<<<SKILL weekly-review>>>", item["text"])
        self.assertEqual(self.bridge.sent, [])

        self.bridge._handle_message({"chat": {"id": 111},
                                     "text": "/skills@JarvisBot unknown"})
        self.assertIsNone(self.bridge.next_command())
        self.assertIn("No skill named 'unknown'", self.bridge.sent[-1][1])

        self.bridge._handle_message({"chat": {"id": 111}, "text": "/skill weekly-review"})
        item = self.bridge.next_command()
        self.assertIsNotNone(item)
        self.assertEqual(item["display"], "/skill weekly-review")

    def test_unpaired_chat_cannot_use_skills(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.", "Do it.")
        self.bridge._handle_message({"chat": {"id": 999}, "text": "/skills"})
        self.assertIsNone(self.bridge.next_command())
        self.assertIn("not paired", self.bridge.sent[-1][1])
        self.assertNotIn("Saved skills", self.bridge.sent[-1][1])

    def test_skills_failure_and_full_queue_do_not_crash(self) -> None:
        sk.create_skill("weekly-review", "Summarise the week.", "Do it.")
        with mock.patch("core.skills.command", side_effect=RuntimeError("boom")):
            self.bridge._handle_message({"chat": {"id": 111}, "text": "/skills"})
        self.assertIn("unavailable", self.bridge.sent[-1][1].lower())
        self.assertIsNone(self.bridge.next_command())

        self.bridge._commands = queue.Queue(maxsize=1)
        self.bridge._commands.put_nowait({"text": "busy", "chat_id": 111})
        self.bridge._handle_message({"chat": {"id": 111}, "text": "/skills weekly-review"})
        self.assertIn("busy", self.bridge.sent[-1][1].lower())


if __name__ == "__main__":
    unittest.main()
