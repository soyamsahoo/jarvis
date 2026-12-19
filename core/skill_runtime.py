"""core/skill_runtime.py — a small, safe runner for script-backed skills.

A script skill is a Python file beside skill.md. It is written by the model,
so it is treated as untrusted code:

  1. STATIC VETTING (ast, before anything runs)
     Only a whitelist of pure-Python modules may be imported (json, math, re,
     statistics, datetime, ...). Calls that reach outside a sandbox are
     refused: open, eval, exec, compile, __import__, getattr/setattr/vars,
     globals/locals, breakpoint. Dunder/private attribute access is rejected
     too, so `().__class__.__bases__` style escapes do not parse.
  2. ISOLATED SUBPROCESS
     The script runs in a separate interpreter with `python -I` (isolated:
     no user site, no PYTHONPATH, no script directory on sys.path), a
     temporary working directory, a minimal environment (no API keys), a
     short timeout, and stdout/stderr captured. Filesystem and network are
     never exposed through the restricted builtins the child uses.
  3. BOUNDED OUTPUT
     The script defines `main(data: dict) -> JSON-serialisable`; the return
     value is capped before it reaches the model.

If vetting or the dry run fails, a skill is never installed. Every public
helper catches its own errors and returns a typed result dictionary — nothing
here raises across the module boundary.
"""
from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

MAX_SCRIPT_CHARS = 12_000
MAX_OUTPUT_CHARS = 6_000
MAX_ERROR_CHARS = 500
MAX_INPUT_CHARS = 8_000
DEFAULT_TIMEOUT = 5.0
MIN_TIMEOUT = 0.2
MAX_TIMEOUT = 15.0

# Pure-Python modules with no filesystem, network, process or OS surface.
ALLOWED_IMPORTS = frozenset({
    "json", "math", "re", "datetime", "statistics", "collections",
    "itertools", "functools", "decimal", "textwrap", "unicodedata",
    "csv", "hashlib", "base64", "string", "random", "operator", "copy",
    "fractions", "calendar", "enum", "dataclasses", "typing", "bisect",
    "heapq", "array", "numbers", "uuid",
})

_BANNED_NAMES = frozenset({
    "open", "eval", "exec", "compile", "__import__", "input", "breakpoint",
    "globals", "locals", "vars", "getattr", "setattr", "delattr", "dir",
    "help", "memoryview", "type", "object", "super", "exit", "quit",
})

_SAFE_BUILTINS = (
    "abs", "all", "any", "bin", "bool", "bytes", "chr", "dict", "divmod",
    "enumerate", "filter", "float", "format", "frozenset", "hash", "hex",
    "int", "isinstance", "iter", "len", "list", "map", "max", "min", "next",
    "oct", "ord", "pow", "range", "repr", "reversed", "round", "set",
    "slice", "sorted", "str", "sum", "tuple", "zip",
    "ValueError", "TypeError", "KeyError", "IndexError", "ZeroDivisionError",
    "RuntimeError", "AttributeError", "StopIteration", "Exception",
    "True", "False", "None",
)

_MARKER = "__SKILL_RESULT__"

# The child harness. It is not user code; it builds restricted builtins,
# executes the vetted script with them, calls main(data) and prints one
# marked JSON line. Any exception is turned into {"ok": false, "error": ...}.
_HARNESS = r'''
import sys, json, io, contextlib
_real_import = __import__
_real_build_class = __build_class__
SAFE = sys.argv[1].split(",")
ALLOWED = set(sys.argv[2].split(","))
class _Blocked:
    def __init__(self, name):
        self.name = name
    def __call__(self, *a, **k):
        raise RuntimeError("not allowed in a skill: " + self.name)
def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    root = str(name).split(".")[0]
    if level != 0 or root not in ALLOWED:
        raise ImportError("import not allowed: " + str(name))
    return _real_import(name, globals, locals, fromlist, level)
builtins = {}
for _n in dir(__builtins__):
    if _n in SAFE:
        builtins[_n] = getattr(__builtins__, _n)
builtins["__import__"] = _safe_import
builtins["__build_class__"] = _real_build_class
script_path = sys.argv[3]
try:
    data = json.loads(sys.stdin.read() or "{}")
    if not isinstance(data, dict):
        data = {"input": data}
    src = io.open(script_path, "r", encoding="utf-8").read()
    ns = {"__builtins__": builtins, "__name__": "skill"}
    exec(compile(src, "skill.py", "exec"), ns)
    main = ns.get("main")
    if not callable(main):
        raise RuntimeError("script must define main(data)")
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        result = main(data)
    out = {"ok": True, "result": result, "print": buf.getvalue()[:2000]}
except BaseException as e:
    msg = (type(e).__name__ + ": " + str(e))[:500]
    out = {"ok": False, "error": msg}
sys.stdout.write("\n__SKILL_RESULT__" + json.dumps(out, ensure_ascii=False, default=str) + "\n")
'''


def _clamp_timeout(value) -> float:
    if isinstance(value, bool):
        return DEFAULT_TIMEOUT
    try:
        n = float(value)
    except (TypeError, ValueError):
        return DEFAULT_TIMEOUT
    if n != n or n <= 0:
        return DEFAULT_TIMEOUT
    return max(MIN_TIMEOUT, min(MAX_TIMEOUT, n))


def vet_script(source) -> list[str]:
    """Static safety check. Returns a list of problems; empty means allowed."""
    problems: list[str] = []
    text = str(source or "")
    if not text.strip():
        return ["the script is empty"]
    if "\x00" in text:
        return ["the script contains a NUL byte"]
    if len(text) > MAX_SCRIPT_CHARS:
        return [f"the script is too long ({len(text)} chars; max {MAX_SCRIPT_CHARS})"]
    try:
        tree = ast.parse(text, filename="skill.py")
    except SyntaxError as e:
        return [f"syntax error on line {e.lineno or 0}: {e.msg}"]
    except (ValueError, RecursionError) as e:
        return [f"the script could not be parsed: {type(e).__name__}"]

    has_main = False
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if node.name == "main" and isinstance(node, ast.FunctionDef):
                has_main = True
            if node.name.startswith("__"):
                problems.append(f"function name '{node.name}' is not allowed")
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names = ([a.name for a in node.names]
                     if isinstance(node, ast.Import)
                     else [node.module or ""])
            if isinstance(node, ast.ImportFrom) and (node.level or 0) != 0:
                problems.append("relative imports are not allowed")
                continue
            for full in names:
                root = str(full or "").split(".")[0]
                if root not in ALLOWED_IMPORTS:
                    problems.append(f"import '{full}' is not allowed")
        elif isinstance(node, ast.Name):
            if node.id in _BANNED_NAMES:
                problems.append(f"'{node.id}' is not allowed")
            elif node.id.startswith("__"):
                problems.append(f"name '{node.id}' is not allowed")
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_"):
                problems.append(f"attribute '{node.attr}' is not allowed")
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            pass
        if len(problems) >= 8:
            break
    if not has_main and not problems:
        problems.append("the script must define a top-level function main(data)")
    # Deduplicate while keeping order.
    seen: list[str] = []
    for p in problems:
        if p not in seen:
            seen.append(p)
    return seen[:8]


def _child_env() -> dict[str, str]:
    """A minimal environment: no API keys, tokens or user profile values."""
    env: dict[str, str] = {}
    for key in ("SYSTEMROOT", "WINDIR", "COMSPEC", "PATH", "TEMP", "TMP"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    for key in ("SYSTEMDRIVE",):
        value = os.environ.get(key)
        if value:
            env[key] = value
    return env


def run_source(source, input_data=None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Vet, then run a script in an isolated child. Never raises."""
    problems = vet_script(source)
    if problems:
        return {"ok": False, "stage": "vet", "problems": problems,
                "error": "; ".join(problems[:3])}
    text = str(source or "")
    data = input_data if isinstance(input_data, dict) else {"input": input_data or ""}
    try:
        raw_input = json.dumps(data, ensure_ascii=False)[:MAX_INPUT_CHARS]
    except (TypeError, ValueError):
        raw_input = "{}"
    limit = _clamp_timeout(timeout)
    tmp = None
    try:
        tmp = tempfile.TemporaryDirectory(prefix="jarvis-skill-run-")
        script_path = Path(tmp.name) / "skill.py"
        script_path.write_text(text, encoding="utf-8")
        cmd = [sys.executable, "-I", "-c", _HARNESS,
               ",".join(_SAFE_BUILTINS), ",".join(sorted(ALLOWED_IMPORTS)),
               str(script_path)]
        kwargs = dict(
            input=raw_input, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=limit, cwd=tmp.name, env=_child_env(),
        )
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        proc = subprocess.run(cmd, **kwargs)
    except subprocess.TimeoutExpired:
        return {"ok": False, "stage": "run",
                "error": f"the script did not finish within {limit:g}s"}
    except Exception as e:
        return {"ok": False, "stage": "run",
                "error": f"the sandbox could not start: {type(e).__name__}"}
    finally:
        if tmp is not None:
            try:
                tmp.cleanup()
            except Exception:
                pass

    out_lines = (proc.stdout or "").splitlines()
    payload = None
    for line in reversed(out_lines):
        if line.startswith(_MARKER):
            try:
                payload = json.loads(line[len(_MARKER):])
            except Exception:
                payload = None
            break
    if not isinstance(payload, dict):
        tail = ((proc.stderr or "") or (proc.stdout or "")).strip()[-MAX_ERROR_CHARS:]
        return {"ok": False, "stage": "run",
                "error": "the script produced no result"
                         + (f": {tail}" if tail else "")}
    if not payload.get("ok"):
        return {"ok": False, "stage": "run",
                "error": str(payload.get("error") or "the script failed")[:MAX_ERROR_CHARS]}
    result = payload.get("result")
    try:
        rendered = json.dumps(result, ensure_ascii=False, default=str)
    except Exception:
        rendered = str(result)
    truncated = len(rendered) > MAX_OUTPUT_CHARS
    if truncated:
        rendered = rendered[:MAX_OUTPUT_CHARS].rstrip() + "…"
    return {"ok": True, "stage": "done", "result": result,
            "text": rendered, "truncated": bool(truncated),
            "printed": str(payload.get("print") or "")[:2000]}


def test_script(source, sample_input=None, timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Dry-run a draft skill script in the sandbox without installing it."""
    return run_source(source, sample_input if sample_input is not None else {},
                      timeout=timeout)


def parse_args(args) -> dict:
    """Turn the text after a skill name into the dict passed to main()."""
    text = str(args or "").strip()[:MAX_INPUT_CHARS]
    if not text:
        return {"input": ""}
    if text[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
        except ValueError:
            return {"input": text}
        if isinstance(parsed, dict):
            return parsed
        return {"input": parsed}
    return {"input": text}


def run_script_file(script_path, args="", timeout: float = DEFAULT_TIMEOUT) -> dict:
    """Run an installed skill script (inside a skill folder). Never raises."""
    try:
        path = Path(script_path)
        if not path.is_file() or path.suffix.lower() != ".py":
            return {"ok": False, "stage": "vet",
                    "error": "the skill's script file is missing"}
        source = path.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return {"ok": False, "stage": "vet",
                "error": f"the skill script could not be read: {type(e).__name__}"}
    return run_source(source, parse_args(args), timeout=timeout)
