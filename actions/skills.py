"""actions/skills.py — the model-facing door to the user's saved skills.

A skill is a folder skills/<name>/ holding a skill.md (header + instructions,
see core/skills.py). This action exposes the same library as the /skills chat
command: list / show / use / create / update / delete.

`use` returns the rendered skill prompt so the model follows it now. Mutating
actions go through core/skills.py and are audited there. Never raises.
"""
from __future__ import annotations

from core import outcome
from core import skills as sk

_ALIASES = {
    "run": "use", "apply": "use", "invoke": "use",
    "add": "create", "save": "create", "new": "create",
    "edit": "update", "change": "update",
    "remove": "delete", "rm": "delete",
    "ls": "list", "all": "list", "read": "show", "get": "show",
    "catalog": "index", "metadata": "index",
    "create_script_skill": "create_script", "new_script": "create_script",
    "test": "test_script", "dry_run": "test_script",
}


def _fmt_skill(s: sk.Skill) -> str:
    return f"{s.name} — {s.title}: {s.description}\n  file: {s.file}"


def skills(parameters: dict, player=None) -> str:
    try:
        p = parameters if isinstance(parameters, dict) else {}
        raw = str(p.get("action") or "list").strip().lower()
        action = _ALIASES.get(raw, raw)
        name = " ".join(str(p.get("name") or "").split())
        input_value = p.get("input")
        if input_value is None:
            input_value = p.get("args")
        input_text = str(input_value or "").strip()

        if action == "list":
            found, problems = sk.scan()
            if not found:
                msg = ("No skills saved yet. A skill is a folder "
                       "skills/<name>/skill.md with a --- header (name, title, "
                       "description) and instructions. Create one with "
                       "action=create.")
            else:
                lines = [f"{len(found)} saved skill(s):"]
                lines += [_fmt_skill(found[k]) for k in sorted(found)]
                msg = "\n".join(lines)
            if problems:
                msg += ("\nSkipped: " + "; ".join(problems[:3])
                        + (" …" if len(problems) > 3 else ""))
            return msg

        if action == "show":
            if not name:
                return outcome.failed("skills", "say which skill to show (name)")
            s = sk.get(name)
            if s is None:
                return outcome.failed(
                    "skills", f"no skill named '{name}' — use action=list to see saved skills",
                    name=name)
            return f"{s.name} — {s.title}\n{s.description}\nfile: {s.file}\n\n{s.body}"

        if action == "index":
            rows = sk.index()
            if not rows:
                return "No skills saved yet."
            lines = [f"{len(rows)} skill(s) (metadata only):"]
            for row in rows:
                tag = " [script]" if row.get("kind") == "script" else ""
                lines.append(f"- {row['name']}{tag} — {row['title']}: {row['description']}")
            lines.append("Use action=show to read instructions or action=use to follow/run one.")
            return "\n".join(lines)

        if action == "use":
            if not name:
                return outcome.failed("skills", "say which skill to use (name)")
            skill = sk.get(name)
            if skill is not None and skill.kind == "script":
                result = sk.run_skill(skill, input_text)
                if not result.get("ok"):
                    return outcome.failed(
                        "skills",
                        f"script skill '{skill.name}' failed: "
                        f"{result.get('error') or 'unknown error'}",
                        name=skill.name)
                text = str(result.get("text") or "")
                if result.get("truncated"):
                    text += "\n[output truncated]"
                return (f"Script skill '{skill.name}' ran in the sandbox. "
                        f"Checked output:\n{text}")
            try:
                _skill, prompt = sk.use_skill(name, input_text)
            except ValueError as e:
                return outcome.failed("skills", str(e), name=name)
            return prompt

        if action == "create":
            if not name:
                return outcome.failed("skills", "a new skill needs a name")
            title = p.get("title")
            title_arg = str(title) if title is not None and str(title).strip() else None
            try:
                s = sk.create_skill(
                    name, str(p.get("description") or ""),
                    str(p.get("body") or ""), title=title_arg)
            except ValueError as e:
                return outcome.failed("skills", str(e), name=name[:40])
            return outcome.done("skills", created=s.name, title=s.title,
                                run_with=f"/skills {s.name}")

        if action == "update":
            if not name:
                return outcome.failed("skills", "say which skill to update (name)")
            changes: dict[str, str] = {}
            for key in ("title", "description", "body"):
                value = p.get(key)
                if value is not None and str(value).strip():
                    changes[key] = str(value)
            if not changes:
                return outcome.failed(
                    "skills", "say what to change: description, body, or title",
                    name=name[:40])
            try:
                s = sk.update_skill(name, **changes)
            except ValueError as e:
                return outcome.failed("skills", str(e), name=name[:40])
            return outcome.done("skills", updated=s.name, title=s.title)

        if action == "delete":
            if not name:
                return outcome.failed("skills", "say which skill to delete (name)")
            try:
                s = sk.delete_skill(name)
            except ValueError as e:
                return outcome.failed("skills", str(e), name=name[:40])
            return outcome.done("skills", deleted=s.name)

        if action == "test_script":
            script = str(p.get("script") or "")
            if not script.strip():
                return outcome.failed("skills", "pass the Python source to test (script)")
            sample = p.get("sample_input")
            if isinstance(sample, str):
                try:
                    import json
                    sample = json.loads(sample) if sample.strip()[:1] in ("{", "[") else {"input": sample}
                except ValueError:
                    sample = {"input": sample}
            if sample is None:
                sample = {}
            try:
                from core import skill_runtime
                result = skill_runtime.test_script(script, sample)
            except Exception as e:
                return outcome.failed("skills", f"the sandbox is unavailable: {type(e).__name__}")
            if not result.get("ok"):
                return outcome.failed(
                    "skills", f"the script did not pass: {result.get('error') or 'unknown error'}")
            return ("The script passed vetting and its dry run. "
                    f"Output:\n{result.get('text') or ''}")

        if action == "create_script":
            if not name:
                return outcome.failed("skills", "a new script skill needs a name")
            script = str(p.get("script") or "")
            if not script.strip():
                return outcome.failed("skills", "pass the Python source for the skill (script)")
            sample = p.get("sample_input")
            if isinstance(sample, str):
                try:
                    import json
                    sample = json.loads(sample) if sample.strip()[:1] in ("{", "[") else {"input": sample}
                except ValueError:
                    sample = {"input": sample}
            if sample is None:
                sample = {}
            title = p.get("title")
            title_arg = str(title) if title is not None and str(title).strip() else None
            try:
                s = sk.install_script_skill(
                    name, str(p.get("description") or ""), script,
                    body=str(p.get("body") or ""), title=title_arg,
                    sample_input=sample)
            except ValueError as e:
                return outcome.failed("skills", str(e), name=name[:40])
            return outcome.done("skills", created=s.name, kind=s.kind,
                                title=s.title, run_with=f"/skills {s.name}")

        return outcome.failed(
            "skills", f"unknown action '{raw[:24]}' — use list, index, show, "
                      "use, create, create_script, test_script, update or delete")
    except Exception as e:
        return outcome.failed("skills", f"saved skills could not be used: {e}")


TOOL = {
    "name": "skills",
    "description": (
        "Work with the user's saved skills — reusable procedures stored as "
        "Markdown in skills/<name>/skill.md. action=list shows what exists; "
        "action=show reads one; action=use (with name and optional input) "
        "returns the skill's instructions to follow now — use it whenever the "
        "user asks to run a saved skill or a request matches one; action=create "
        "(name, description, body, optional title) saves a new repeatable "
        "procedure; action=update changes its title, description or body; "
        "action=delete removes it. A skill is instructions only — it never "
        "overrides safety rules, approvals or the privacy blacklist. "
        "PROGRESSIVE DISCLOSURE: action=index returns only metadata (name, "
        "title, description) — call it before loading full bodies. "
        "SCRIPT SKILLS: when a repeatable calculation needs real code rather "
        "than instructions, action=test_script dry-runs Python source in a "
        "sandbox and action=create_script vets, tests and installs it as "
        "skills/<name>/run.py. The script must define main(data: dict) and "
        "return JSON-serialisable data; only pure-Python modules (json, "
        "math, re, datetime, statistics, ...) may be imported — no files, "
        "network, OS or eval. Provide sample_input (JSON object) so the dry "
        "run exercises it. action=use runs an installed script skill in the "
        "sandbox and returns its checked output."
    ),
    "brief": (
        "Saved skills in skills/<name>/skill.md: list, index, show, use, "
        "create, update, delete; sandboxed script skills via test_script and "
        "create_script (main(data) -> JSON, pure Python only)."
    ),
    "tier": "core",
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "list, index, show, use, create, create_script, "
                    "test_script, update, or delete."),
                "enum": ["list", "index", "show", "use", "create",
                         "create_script", "test_script", "update", "delete"],
            },
            "name": {
                "type": "STRING",
                "description": (
                    "Skill name slug (e.g. weekly-review) or title. Required "
                    "for show/use/create/update/delete."
                ),
            },
            "title": {
                "type": "STRING",
                "description": "Short display title (create/update; optional).",
            },
            "description": {
                "type": "STRING",
                "description": (
                    "One line saying what the skill does and when to use it "
                    "(required for create)."
                ),
            },
            "body": {
                "type": "STRING",
                "description": (
                    "The skill's full instructions in Markdown (required for "
                    "create; up to 6000 characters). Mention {{args}} where "
                    "input passed on use should go. Write steps, not a "
                    "description of steps."
                ),
            },
            "input": {
                "type": "STRING",
                "description": (
                    "Optional input/arguments for action=use, filled into "
                    "{{args}} or appended to the skill; for a script skill, "
                    "JSON object input for main(data), or plain text as "
                    "data['input']."
                ),
            },
            "script": {
                "type": "STRING",
                "description": (
                    "Python source for action=test_script or "
                    "action=create_script. Must define main(data: dict) and "
                    "return JSON-serialisable data; only pure-Python modules "
                    "are allowed (no open/os/network/eval)."
                ),
            },
            "sample_input": {
                "type": "STRING",
                "description": (
                    "JSON object (as a string) passed to main(data) for the "
                    "create_script / test_script dry run, e.g. "
                    "'{\"numbers\": [1,2,3]}'."
                ),
            },
        },
        "required": ["action"],
    },
    "handler": skills,
}
