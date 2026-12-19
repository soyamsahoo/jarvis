"""Example script skill. Copy beside a skill.md whose header has:

    kind: script
    script: run.py

The script runs in an isolated sandbox with restricted builtins and only
pure-Python imports (json, math, re, datetime, statistics, ...). It must
define main(data: dict) and return JSON-serialisable data.
"""


def main(data):
    text = str((data or {}).get("input") or "")
    words = [w for w in text.split() if w]
    return {"words": len(words), "characters": len(text)}
