"""gui/audio.py — the speakers.

`core/sound.py` decides what a cue IS; this file decides when it is heard. The
split is what lets the palette be tested without Qt, and what lets this file be
deleted without touching the music.

HOW A SYNTHESISED CUE REACHES A SPEAKER
    QSoundEffect plays a URL, not a buffer, so each rendered WAV is written once
    to `cache/sound` and loaded from there. Writing happens on a worker thread:
    nine cues are about sixty milliseconds of numpy, but the first launch also
    pays for directory creation and disk writes, and the Qt thread should not
    wait for either. A signal brings the finished files back to the Qt thread,
    which is the only thread allowed to construct a QSoundEffect.

WHY EVERY CALL IS A SIGNAL
    Tools run on worker threads and the window runs on the Qt thread. Rather
    than document "call this only from the GUI", `play()` emits and returns:
    a cue asked for by a log line, a tool or the boot overlay is queued to the
    right thread by Qt itself, so a call from the wrong thread cannot crash it.

WHAT HAPPENS WHEN ANY OF THIS FAILS
    Nothing is said about it. No audio device, a Qt build without QtMultimedia,
    a cache directory that cannot be written — each disables the layer and
    leaves the rest of the app exactly as it was. Sound is the one feature here
    whose failure the user does not need to be told about.
"""
from __future__ import annotations

import threading
from pathlib import Path

from PyQt6.QtCore import QObject, QUrl, pyqtSignal

try:
    from PyQt6.QtMultimedia import QSoundEffect
except Exception:                    # a Qt build without multimedia
    QSoundEffect = None

from core import sound
from memory.config_manager import (
    get_ui_sound_enabled, get_ui_sound_volume,
    save_ui_sound_enabled, save_ui_sound_volume,
)

# Inside the project, on the same drive as everything else. Nothing generated
# here is worth keeping across a reinstall, so it is ignored by git.
CACHE_DIR = Path(__file__).resolve().parent.parent / "cache" / "sound"


class UiSounds(QObject):
    """Preloaded, volume-controlled playback for `core.sound`'s palette."""

    _ready_sig = pyqtSignal()
    _play_sig = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._enabled = bool(get_ui_sound_enabled())
        self._volume = float(get_ui_sound_volume())
        self._effects: dict[str, "QSoundEffect"] = {}
        self._prepared = False
        self._ready_sig.connect(self._load)
        self._play_sig.connect(self._do_play)
        if QSoundEffect is None:
            print("[Sound] QtMultimedia is unavailable — UI sounds disabled.")

    # ── state ────────────────────────────────────────────────────────────────

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def volume(self) -> float:
        return self._volume

    def set_enabled(self, on: bool) -> None:
        self._enabled = bool(on)
        try:
            save_ui_sound_enabled(self._enabled)
        except Exception as e:
            print(f"[Sound] could not save the switch: {e}")

    def set_volume(self, value: float) -> None:
        self._volume = max(0.0, min(1.0, float(value)))
        for eff in self._effects.values():
            try:
                eff.setVolume(self._volume)
            except Exception:
                pass
        try:
            save_ui_sound_volume(self._volume)
        except Exception as e:
            print(f"[Sound] could not save the volume: {e}")

    # ── loading ──────────────────────────────────────────────────────────────

    def prepare(self) -> None:
        """Render and cache every cue off the Qt thread, once."""
        if self._prepared or QSoundEffect is None:
            return
        self._prepared = True
        threading.Thread(target=self._write_cache, daemon=True,
                         name="sound-cache").start()

    def _write_cache(self) -> None:
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            wanted = set()
            for name in sound.NAMES:
                data = sound.wav_bytes(name)
                path = CACHE_DIR / f"{name}-v{sound.VERSION}.wav"
                wanted.add(path.name)
                if not path.exists() or path.stat().st_size != len(data):
                    path.write_bytes(data)
            # A retuned cue changes its version and leaves the old file behind;
            # this is the only place that knows which files are current.
            for stale in CACHE_DIR.glob("*.wav"):
                if stale.name not in wanted:
                    try:
                        stale.unlink()
                    except Exception:
                        pass
        except Exception as e:
            print(f"[Sound] cache not written: {e}")
        finally:
            # Emitted from the worker: Qt queues it onto the thread that owns
            # this object, which is where the effects must be built. If the
            # window was closed while the cache was still warming, the wrapper
            # is already deleted — that is a shutdown, not a failure.
            try:
                self._ready_sig.emit()
            except RuntimeError:
                pass

    def _load(self) -> None:
        if QSoundEffect is None:
            return
        for name in sound.NAMES:
            path = CACHE_DIR / f"{name}-v{sound.VERSION}.wav"
            if not path.exists():
                continue
            try:
                eff = QSoundEffect(self)
                eff.setSource(QUrl.fromLocalFile(str(path)))
                eff.setLoopCount(1)
                eff.setVolume(self._volume)
                self._effects[name] = eff
            except Exception as e:
                print(f"[Sound] could not load {name}: {e}")

    # ── playing ──────────────────────────────────────────────────────────────

    def play(self, name: str) -> None:
        """Ask for a cue. Safe from any thread; silent when switched off."""
        if not self._enabled or name not in sound.CUES:
            return
        try:
            self._play_sig.emit(name)
        except RuntimeError:
            pass                      # window already torn down

    def _do_play(self, name: str) -> None:
        eff = self._effects.get(name)
        if eff is None:
            return
        try:
            if eff.status() == QSoundEffect.Status.Error:
                return
            eff.play()
        except Exception:
            pass

    def is_ready(self) -> bool:
        return bool(self._effects)
