"""core/watches.py - things the user asked JARVIS to keep an eye on.

A watch is a small persistent condition:

    file     a file appears in a folder, or an existing file changes
    process  a program starts or stops
    window   a window title appears or disappears

The engine polls once every two seconds on one daemon thread, compares the
current world with the baseline it recorded when the watch was created, and
calls a notifier when the condition becomes true. It never reads screen content,
never calls a model, and needs no network. The model only creates and describes
watches; this file decides when one fires.

WHY A POLLER RATHER THAN OS EVENTS
    One implementation covers files, processes and windows. It needs no pywin32
    and no platform-specific file-change API. Every check compares state rather
    than consuming an event, so a missed notification is not lost: the next poll
    sees the new file or the running process and fires then. The cost is a
    two-second granularity, which is right for "tell me when..." and wrong for
    sub-second automation. That is a stated limit, not an accident.

PERSISTENCE
    Watches live in memory/watches.json, written atomically. The baseline is
    saved with them, so a watch created before a restart still notices something
    that happened while JARVIS was off - once, with "while I was not running" in
    the detail. A missing or corrupt file is ignored rather than fatal.

THREADING
    add/remove/list may be called from any thread. The poll thread and the GUI
    share one RLock. The notifier is called outside the lock, so a slow speech
    call cannot stall the HUD or the next poll.
"""
from __future__ import annotations

import fnmatch
import json
import os
import threading
import time
import uuid
from itertools import islice
from pathlib import Path
from typing import Callable

_BASE_DIR = Path(__file__).resolve().parent.parent
_STORE = _BASE_DIR / "memory" / "watches.json"
_POLL_SECONDS = 2.0
_COOLDOWN_SECONDS = 30.0
_MAX_WATCHES = 40
_MAX_FILE_BASELINE = 5000
_MAX_PROCESS_BASELINE = 2000
_MAX_WINDOW_BASELINE = 1000

# What a caller may ask for. The action layer validates the same words, but the
# engine is also a library and should not trust its input.
_KINDS = ("file", "process", "window")
_MODES = {
    "file": ("appear", "change"),
    "process": ("start", "stop"),
    "window": ("appear", "disappear"),
}


def _normalise_process(name: str) -> str:
    text = str(name or "").strip().lower()
    # A model may send a path, a display name, or an .exe name. The process
    # table exposes the executable stem; compare in that shape.
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    if text.endswith(".exe"):
        text = text[:-4]
    return text.strip()


def _window_titles() -> set[str]:
    """Titles currently on screen. Raises RuntimeError when unsupported."""
    try:
        import pygetwindow as gw
    except Exception as e:
        raise RuntimeError(
            "window watching needs pygetwindow, which is not available here"
        ) from e
    try:
        titles = gw.getAllTitles()
    except Exception as e:
        raise RuntimeError(f"this system will not list window titles ({e})") from e
    return {str(t).strip() for t in titles if str(t).strip()}


def _process_names() -> set[str]:
    try:
        import psutil
    except Exception:
        return set()
    names: set[str] = set()
    try:
        for proc in psutil.process_iter(["name"]):
            try:
                name = _normalise_process((proc.info or {}).get("name") or "")
                if name:
                    names.add(name)
            except Exception:
                continue
    except Exception:
        pass
    return names


class WatchEngine:
    def __init__(self, store: Path = _STORE):
        self._store = Path(store)
        self._lock = threading.RLock()
        self._watches: list[dict] = []
        self._notify: Callable[[dict, str], None] | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._loaded = False
        self._last_save_error = 0.0

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        with self._lock:
            self._load_locked()
            if self._thread and self._thread.is_alive():
                return
            self._stop.clear()
            self._thread = threading.Thread(
                target=self._loop, daemon=True, name="watch-engine")
            self._thread.start()
        print(f"[Watches] engine started with {len(self.list())} watch(es)")

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        th = self._thread
        if th and th.is_alive() and th is not threading.current_thread():
            th.join(timeout)

    def set_notify(self, fn: Callable[[dict, str], None] | None) -> None:
        with self._lock:
            self._notify = fn

    # -- public API --------------------------------------------------------
    def add(self, kind: str, target: str, *, pattern: str = "*",
            mode: str = "", message: str = "", once: bool = True) -> dict:
        kind = str(kind or "").strip().lower()
        if kind not in _KINDS:
            raise ValueError("kind must be one of: file, process, window")
        target = str(target or "").strip()
        if not target:
            raise ValueError("target is required")
        mode = str(mode or "").strip().lower() or _MODES[kind][0]
        if mode not in _MODES[kind]:
            raise ValueError(
                f"mode for {kind} must be one of: {', '.join(_MODES[kind])}")
        pattern = str(pattern or "*").strip() or "*"
        if kind == "file":
            # Probe now so an unsupported path fails at creation, not silently
            # two seconds later.
            p = Path(os.path.expandvars(target)).expanduser()
            target = str(p)
            is_dir = p.is_dir() if p.exists() else not p.suffix
            baseline = self._file_baseline(target, pattern, mode, is_dir)
            target_kind = "dir" if is_dir else "file"
        elif kind == "process":
            target = _normalise_process(target)
            if not target:
                raise ValueError("target is not a usable process name")
            baseline = sorted(_process_names())[:_MAX_PROCESS_BASELINE]
            target_kind = "process"
        else:
            # Raises a friendly RuntimeError when the platform cannot list
            # windows; the action layer turns that into a sentence.
            titles = _window_titles()
            target = target.strip()
            baseline = sorted(t for t in titles if target.lower() in t.lower())
            target_kind = "window"

        message = str(message or "").strip()
        if not message:
            message = self._default_message(kind, target, pattern, mode)

        watch = {
            "id": "w_" + uuid.uuid4().hex[:8],
            "kind": kind,
            "target": target,
            "target_kind": target_kind,
            "pattern": pattern,
            "mode": mode,
            "message": message[:180],
            "once": bool(once),
            "enabled": True,
            "created": time.time(),
            "last_fired": 0.0,
            "fired_count": 0,
            "baseline": baseline,
            "baseline_at": time.time(),
        }
        with self._lock:
            self._load_locked()
            self._prune_for_new()
            self._watches.append(watch)
            self._save_locked()
        return self._public(watch)

    def remove(self, watch_id: str) -> int:
        watch_id = str(watch_id or "").strip()
        if not watch_id:
            return 0
        with self._lock:
            self._load_locked()
            before = len(self._watches)
            self._watches = [w for w in self._watches if w.get("id") != watch_id]
            removed = before - len(self._watches)
            if removed:
                self._save_locked()
            return removed

    def remove_matching(self, text: str) -> int:
        """Remove watches whose target or message contains `text` (case-insensitive)."""
        needle = str(text or "").strip().lower()
        if not needle:
            return 0
        with self._lock:
            self._load_locked()
            keep, removed = [], 0
            for w in self._watches:
                hay = f"{w.get('target', '')} {w.get('message', '')}".lower()
                if needle in hay:
                    removed += 1
                else:
                    keep.append(w)
            if removed:
                self._watches = keep
                self._save_locked()
            return removed

    def clear(self) -> int:
        with self._lock:
            self._load_locked()
            n = len(self._watches)
            self._watches = []
            if n:
                self._save_locked()
            return n

    def list(self, include_disabled: bool = True) -> list[dict]:
        with self._lock:
            self._load_locked()
            # A builtin lookup, not the module-level wrapper of the same name.
            items = [dict(w) for w in self._watches]
        if not include_disabled:
            items = [w for w in items if w.get("enabled")]
        items.sort(key=lambda w: (not w.get("enabled", True),
                                  -float(w.get("created") or 0)))
        return [self._public(w) for w in items]

    def get(self, watch_id: str) -> dict | None:
        watch_id = str(watch_id or "").strip()
        with self._lock:
            self._load_locked()
            for w in self._watches:
                if w.get("id") == watch_id:
                    return self._public(w)
        return None

    @staticmethod
    def describe(watch: dict) -> str:
        kind = watch.get("kind", "")
        target = watch.get("target", "")
        mode = watch.get("mode", "")
        pattern = watch.get("pattern") or "*"
        if kind == "file":
            where = target if watch.get("target_kind") == "file" else f"{target}\\{pattern}"
            return f"{'new file' if mode == 'appear' else 'changed'}: {where}"
        if kind == "process":
            return f"{'starts' if mode == 'start' else 'stops'}: {target}"
        return f"{'window appears' if mode == 'appear' else 'window closes'}: {target}"

    # -- polling -----------------------------------------------------------
    def _loop(self) -> None:
        while not self._stop.wait(_POLL_SECONDS):
            try:
                self._poll_once()
            except Exception as e:
                print(f"[Watches] poll skipped: {e}")

    def _poll_once(self) -> None:
        with self._lock:
            self._load_locked()
            watches = [dict(w) for w in self._watches if w.get("enabled")]
            notify = self._notify

        checked: list[tuple[dict, str]] = []
        for watch in watches:
            try:
                detail = self._check(watch)
            except Exception as e:
                print(f"[Watches] {watch.get('id')} check failed: {e}")
                continue
            checked.append((watch, detail))

        # A baseline is state, not a notification: persist it even when nothing
        # fired, or a restart would compare against a stale world. One write per
        # poll at most.
        #
        # The exception is a watch held back by its cooldown. Its baseline must
        # NOT advance, or the change it just saw would be lost: the next poll
        # would compare against a world where the change had already happened.
        # Leaving the baseline alone makes the trigger pending, so it fires as
        # soon as the cooldown allows.
        now = time.time()
        held: set[str] = set()
        for watch, detail in checked:
            if not detail or watch.get("once"):
                continue
            last = float(watch.get("last_fired") or 0.0)
            if (now - last) < _COOLDOWN_SECONDS:
                held.add(str(watch.get("id")))

        with self._lock:
            baseline_changed = False
            for watch, _ in checked:
                if str(watch.get("id")) in held:
                    continue
                live = next((w for w in self._watches
                             if w.get("id") == watch.get("id")), None)
                if live is None:
                    continue
                if live.get("baseline") != watch.get("baseline"):
                    live["baseline"] = watch.get("baseline")
                    baseline_changed = True
                if live.pop("_from_disk", False):
                    baseline_changed = True
            if baseline_changed:
                self._save_locked()

        for watch, detail in checked:
            if not detail or str(watch.get("id")) in held:
                continue
            detail = self._age_detail(watch, detail)
            with self._lock:
                live = next((w for w in self._watches if w.get("id") == watch.get("id")), None)
                if live is None or not live.get("enabled"):
                    continue
                live["last_fired"] = now
                live["fired_count"] = int(live.get("fired_count") or 0) + 1
                if live.get("once"):
                    live["enabled"] = False
                self._save_locked()
                public = self._public(live)
            print(f"[Watches] fired {public['id']}: {detail}")
            if notify is not None:
                try:
                    notify(public, detail)
                except Exception as e:
                    print(f"[Watches] notifier failed: {e}")

    def _check(self, watch: dict) -> str:
        kind = watch.get("kind")
        mode = watch.get("mode")
        if kind == "file":
            return self._check_file(watch)
        if kind == "process":
            return self._check_process(watch)
        if kind == "window":
            return self._check_window(watch)
        return ""

    def _check_file(self, watch: dict) -> str:
        target = watch["target"]
        pattern = watch.get("pattern") or "*"
        is_dir = watch.get("target_kind") != "file"
        if watch.get("mode") == "change":
            current = self._file_state(target, pattern, is_dir)
            baseline = watch.get("baseline") or {}
            changed = []
            if isinstance(baseline, dict) and baseline:
                for path, meta in current.items():
                    old = baseline.get(path)
                    if old is None:
                        changed.append((path, "new"))
                    elif old != meta:
                        changed.append((path, "changed"))
            watch["baseline"] = current
            if not changed:
                return ""
            return self._file_detail(changed)

        current = set(self._file_list(target, pattern, is_dir))
        baseline = set(watch.get("baseline") or [])
        new = sorted(current - baseline)
        watch["baseline"] = sorted(current)[:_MAX_FILE_BASELINE]
        if not new:
            return ""
        return self._file_detail([(p, "new") for p in new])

    def _check_process(self, watch: dict) -> str:
        target = _normalise_process(watch.get("target"))
        current = _process_names()
        baseline = set(watch.get("baseline") or [])
        watch["baseline"] = sorted(current)[:_MAX_PROCESS_BASELINE]
        if watch.get("mode") == "start":
            if target in current and target not in baseline:
                return f"process started: {target}"
        else:
            if target not in current and target in baseline:
                return f"process stopped: {target}"
        return ""

    def _check_window(self, watch: dict) -> str:
        target = str(watch.get("target") or "")
        current = {t for t in _window_titles() if target.lower() in t.lower()}
        baseline = set(watch.get("baseline") or [])
        watch["baseline"] = sorted(current)[:_MAX_WINDOW_BASELINE]
        if watch.get("mode") == "appear":
            new = sorted(current - baseline)
            if new:
                return f"window appeared: {new[0][:120]}"
        else:
            gone = sorted(baseline - current)
            if gone:
                return f"window closed: {gone[0][:120]}"
        return ""

    # -- helpers -----------------------------------------------------------
    def _file_list(self, target: str, pattern: str, is_dir: bool) -> list[str]:
        p = Path(target)
        if not is_dir:
            return [str(p)] if p.is_file() else []
        if not p.is_dir():
            return []
        try:
            return [str(x) for x in islice(p.glob(pattern), _MAX_FILE_BASELINE)]
        except Exception:
            return []

    def _file_state(self, target: str, pattern: str, is_dir: bool) -> dict:
        state: dict[str, list] = {}
        for name in self._file_list(target, pattern, is_dir):
            try:
                st = Path(name).stat()
                state[name] = [int(st.st_mtime_ns), int(st.st_size)]
            except Exception:
                continue
        return state

    def _file_baseline(self, target: str, pattern: str, mode: str, is_dir: bool):
        if mode == "change":
            return self._file_state(target, pattern, is_dir)
        return sorted(self._file_list(target, pattern, is_dir))[:_MAX_FILE_BASELINE]

    @staticmethod
    def _file_detail(changed: list[tuple[str, str]]) -> str:
        names = []
        for path, how in changed[:3]:
            name = Path(path).name
            names.append(f"{name} ({how})")
        more = len(changed) - len(names)
        text = ", ".join(names)
        if more > 0:
            text += f" and {more} more"
        return text or "a watched file changed"

    @staticmethod
    def _age_detail(watch: dict, detail: str) -> str:
        """Say when the change happened while JARVIS was not watching.

        `_from_disk` is set for one poll after a restart. Without it, a watch
        created ten minutes ago would claim every trigger happened while the
        assistant was off.
        """
        if not watch.get("_from_disk"):
            return detail
        try:
            since = time.time() - float(watch.get("baseline_at") or 0)
        except Exception:
            since = 0
        if since > 300 and "while" not in detail:
            return f"{detail} (while I was not running)"
        return detail

    @staticmethod
    def _default_message(kind: str, target: str, pattern: str, mode: str) -> str:
        if kind == "file":
            if mode == "appear":
                return f"A new file appeared in {target}"
            return f"A watched file changed in {target}"
        if kind == "process":
            return f"{target} {'started' if mode == 'start' else 'stopped'}"
        return f"{target} {'appeared' if mode == 'appear' else 'closed'}"

    def _prune_for_new(self) -> None:
        if len(self._watches) < _MAX_WATCHES:
            return
        # Drop the oldest finished watch first, then the oldest one overall.
        for predicate in (lambda w: not w.get("enabled"),
                          lambda w: True):
            candidates = [w for w in self._watches if predicate(w)]
            if candidates:
                oldest = min(candidates, key=lambda w: float(w.get("created") or 0))
                self._watches.remove(oldest)
                return

    @staticmethod
    def _public(watch: dict) -> dict:
        return {
            "id": watch.get("id"),
            "kind": watch.get("kind"),
            "target": watch.get("target"),
            "target_kind": watch.get("target_kind"),
            "pattern": watch.get("pattern"),
            "mode": watch.get("mode"),
            "message": watch.get("message"),
            "once": bool(watch.get("once")),
            "enabled": bool(watch.get("enabled")),
            "created": watch.get("created"),
            "last_fired": watch.get("last_fired"),
            "fired_count": int(watch.get("fired_count") or 0),
            "summary": WatchEngine.describe(watch),
        }

    # -- persistence -------------------------------------------------------
    def _load_locked(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            if not self._store.exists():
                return
            data = json.loads(self._store.read_text(encoding="utf-8"))
            raw = data.get("watches") if isinstance(data, dict) else data
            if not isinstance(raw, list):
                return
            clean = []
            for w in raw:
                if not isinstance(w, dict) or not w.get("id") or not w.get("kind"):
                    continue
                if w.get("kind") not in _KINDS:
                    continue
                w["_from_disk"] = True
                clean.append(w)
            self._watches = clean
        except Exception as e:
            print(f"[Watches] {self._store.name} ignored: {e}")

    def _save_locked(self) -> None:
        try:
            self._store.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._store.with_name(self._store.name + ".tmp")
            # Never persist a field that exists only for this process.
            clean = [{k: v for k, v in w.items() if not str(k).startswith("_")}
                     for w in self._watches]
            payload = {"version": 1, "watches": clean}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                           encoding="utf-8")
            for attempt in range(10):
                try:
                    os.replace(tmp, self._store)
                    return
                except PermissionError:
                    if attempt == 9:
                        raise
                    time.sleep(0.03)
        except Exception as e:
            now = time.time()
            if now - self._last_save_error > 60:
                self._last_save_error = now
                print(f"[Watches] could not save: {e}")


# One engine for the process. Importing this module does not start a thread;
# main.py calls start() once the UI exists.
_ENGINE = WatchEngine()


def set_notify(fn: Callable[[dict, str], None] | None) -> None:
    _ENGINE.set_notify(fn)


def start() -> None:
    _ENGINE.start()


def stop(timeout: float = 2.0) -> None:
    _ENGINE.stop(timeout)


def add(kind: str, target: str, *, pattern: str = "*", mode: str = "",
        message: str = "", once: bool = True) -> dict:
    return _ENGINE.add(kind, target, pattern=pattern, mode=mode,
                       message=message, once=once)


def remove(watch_id: str) -> int:
    return _ENGINE.remove(watch_id)


def remove_matching(text: str) -> int:
    return _ENGINE.remove_matching(text)


def clear() -> int:
    return _ENGINE.clear()


def list_watches(include_disabled: bool = True) -> list[dict]:
    return _ENGINE.list(include_disabled=include_disabled)


def get(watch_id: str) -> dict | None:
    return _ENGINE.get(watch_id)


def describe(watch: dict) -> str:
    return WatchEngine.describe(watch)
