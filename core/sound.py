"""core/sound.py — the sound of the system, made rather than shipped.

WHY THERE ARE NO AUDIO FILES
    A folder of WAVs is a folder of decisions someone else made: a different
    room, a different decade, a different idea of what a computer should sound
    like. It is also a licensing question and 2 MB in the tree for four seconds
    of noise.

    Everything here is synthesised at import time from sine partials. Nine cues
    cost about sixty milliseconds to build, weigh nothing on disk, and can be
    retuned by changing a list of frequencies instead of hunting for a file.
    There is no network, no codec, no asset pipeline — the palette is arithmetic.

WHY IT IS QT-FREE
    Qt can play a sound; it cannot be asked whether a chord resolves. Keeping
    synthesis pure numpy means the interesting properties — it is deterministic,
    nothing clips, every cue ends at zero, the quiet cues are actually quieter
    than the loud ones — are testable in the ordinary suite without an
    application object or an audio device. `gui/audio.py` is the seventeen lines
    that hand a rendered buffer to QSoundEffect.

WHAT THE PALETTE IS FOR
    Each cue is a piece of grammar, not decoration. A rising fifth means "I am
    listening now"; the same interval falling means "that is done"; a low minor
    second means "that failed" and is deliberately dull rather than alarming.
    They are short — the longest is under two seconds — because a sound that
    outlives the moment it describes becomes an advertisement.

    Relative loudness is authored per cue (`TARGET`), not normalised to a
    common peak: a thinking tick that is as loud as the boot chord is a smoke
    alarm. The mixer multiplies all of them by one user-facing volume.
"""
from __future__ import annotations

import io
import math
import wave
from functools import lru_cache

import numpy as np

SR = 44100                 # one rate for every cue; no resampling anywhere
PEAK = 0.9                 # absolute ceiling, before the per-cue target

# Bumped whenever a cue's shape changes. The cache filename carries it, so a
# retuned palette is not served from an old WAV on the next launch.
VERSION = 1

# What each cue is allowed to peak at. These are the mix decisions: the boot
# chord is the loudest thing the system says, the thinking tick is the quietest
# thing it can say without being inaudible under a fan.
TARGET = {
    "boot":      0.78,
    "wake":      0.44,
    "listen":    0.46,
    "think":     0.14,
    "done":      0.42,
    "error":     0.50,
    "alert":     0.58,
    "sleep":     0.26,
    "powerdown": 0.62,
}

# name -> (seconds, what it means). The duration is the authored length of the
# buffer, tail included; `render` is guaranteed to return exactly this many
# samples so a caller can reason about overlap without decoding anything.
CUES = {
    "boot":      (1.70, "power on — a low chord blooms and settles"),
    "wake":      (0.80, "attention returning — a soft rise"),
    "listen":    (0.34, "the microphone is open — rising fifth"),
    "think":     (0.10, "work in progress — a single quiet tick"),
    "done":      (0.46, "finished — the same fifth, falling"),
    "error":     (0.44, "that did not work — two dull low beats"),
    "alert":     (0.90, "something needs you — three rising notes"),
    "sleep":     (0.70, "standing down — a soft fall"),
    "powerdown": (1.30, "shutting down — the chord, resolving downward"),
}

# A struck-glass spectrum: the fundamental, then partials that are quieter and
# die away faster as they climb, which is what makes a sine stack read as a bell
# instead of an organ.
_BELL = ((1.0, 1.00), (2.0, 0.30), (3.0, 0.13), (4.16, 0.055), (5.43, 0.025))
# A warmer stack for chords: odd partials only, gently rolled off.
_WARM = ((1.0, 1.00), (2.0, 0.34), (3.0, 0.17), (4.0, 0.06))


# ── Primitives ───────────────────────────────────────────────────────────────

def _samples(seconds: float) -> int:
    return max(1, int(round(SR * float(seconds))))


def _attack(n: int, seconds: float = 0.004) -> np.ndarray:
    """An exponential bloom. A straight line to full amplitude has a corner at
    the join, and a corner is a click — the one thing a UI sound must not do."""
    t = np.arange(n) / SR
    attack = max(1e-4, float(seconds))
    return 1.0 - np.exp(-t / (attack / 3.0))


def _release(sig: np.ndarray, seconds: float = 0.06) -> np.ndarray:
    """Cosine taper over the tail so the buffer ends at exactly zero."""
    n = sig.shape[0]
    r = min(n, max(1, _samples(seconds)))
    if r < 2:
        return sig
    ramp = 0.5 * (1.0 + np.cos(np.linspace(0.0, math.pi, r)))
    sig = sig.copy()
    sig[-r:] *= ramp
    return sig


def _bell(freq: float, seconds: float, *, tau: float = 0.25,
          partials=_BELL) -> np.ndarray:
    """A struck tone. `tau` is the decay of the fundamental, in seconds."""
    n = _samples(seconds)
    t = np.arange(n) / SR
    sig = np.zeros(n, dtype=np.float64)
    for mult, level in partials:
        decay = tau / (1.0 + 0.55 * (mult - 1.0))
        sig += level * np.sin(2.0 * math.pi * freq * mult * t) * np.exp(-t / decay)
    sig *= _attack(n, 0.003)
    return _release(sig, 0.05)


def _chord(freqs, seconds: float, *, tau: float = 0.9,
           partials=_WARM) -> np.ndarray:
    """Several bells started together, summed. Used where a chord should sound
    like one event rather than several notes that happen to overlap."""
    n = _samples(seconds)
    out = np.zeros(n, dtype=np.float64)
    for f in freqs:
        v = _bell(float(f), seconds, tau=tau, partials=partials)
        out[:v.shape[0]] += v
    return out


def _sweep(f0: float, f1: float, seconds: float, *, attack: float = 0.12,
           release: float = 0.22) -> np.ndarray:
    """An exponential glide — the pitch moves by ratio, not by hertz, which is
    how a rise sounds even and a linear ramp sounds like it stalls at the end."""
    n = _samples(seconds)
    u = np.linspace(0.0, 1.0, n)
    freqs = float(f0) * (float(f1) / float(f0)) ** u
    phase = 2.0 * math.pi * np.cumsum(freqs) / SR
    sig = np.sin(phase) * (1.0 - np.exp(-np.arange(n) / SR / (max(1e-4, attack) / 3.0)))
    sig *= np.exp(-np.maximum(0.0, u - 0.65) / 0.22)
    sig *= np.sin(np.pi * np.clip(u * 0.5 + 0.5, 0.0, 1.0)) ** 0.15
    return _release(sig, release)


def _place(buf: np.ndarray, sig: np.ndarray, at: float) -> None:
    """Add `sig` into `buf` starting at `at` seconds, clipping to the buffer."""
    start = max(0, _samples(at))
    if start >= buf.shape[0]:
        return
    end = min(buf.shape[0], start + sig.shape[0])
    if end > start:
        buf[start:end] += sig[: end - start]


def _mix(seconds: float, *parts) -> np.ndarray:
    """`parts` are (start_seconds, buffer) pairs."""
    out = np.zeros(_samples(seconds), dtype=np.float64)
    for at, sig in parts:
        _place(out, sig, at)
    return out


# ── The cues ─────────────────────────────────────────────────────────────────
# Frequencies are written out rather than computed from a key, because a cue is
# a fixed musical object and a reader should be able to see the interval.

_A2, _A3, _A4, _A5 = 110.00, 220.00, 440.00, 880.00
_C4, _C5 = 261.63, 523.25
_D6 = 1174.66
_E3, _E4, _E5, _E6 = 164.81, 329.63, 659.25, 1318.51
_G5 = 783.99


def _cue_boot() -> np.ndarray:
    # A minor add9: root, fifth, octave, minor third, ninth. The ninth (B) is
    # what keeps it from sounding like a warning; it is the difference between
    # "power on" and "fire alarm".
    body = _chord((_A2, _E3, _A3, _C4, _E4, 493.88), 1.70, tau=0.95)
    shimmer = _bell(_E6, 1.25, tau=0.42, partials=_BELL[1:])
    thump = _bell(_A2, 0.55, tau=0.16, partials=((1.0, 1.0), (2.0, 0.18)))
    return _mix(1.70, (0.00, thump), (0.06, body * 0.85), (0.34, shimmer * 0.12))


def _cue_wake() -> np.ndarray:
    rise = _sweep(_E4, _A5, 0.62, attack=0.16, release=0.18)
    ping = _bell(_A5, 0.34, tau=0.14)
    return _mix(0.80, (0.00, rise * 0.5), (0.30, ping * 0.35))


def _cue_listen() -> np.ndarray:
    # A5 -> E6: a perfect fifth up, two short glass pings that overlap.
    return _mix(0.34, (0.00, _bell(_A5, 0.26, tau=0.11) * 0.7),
                (0.085, _bell(_E6, 0.25, tau=0.09) * 0.8))


def _cue_think() -> np.ndarray:
    # Barely there on purpose: this one repeats while work is happening.
    n = _samples(0.10)
    t = np.arange(n) / SR
    sig = (np.sin(2 * math.pi * 620.0 * t)
           + 0.25 * np.sin(2 * math.pi * 1240.0 * t))
    sig *= np.exp(-t / 0.018) * _attack(n, 0.002)
    return _release(sig * 0.8, 0.02)


def _cue_done() -> np.ndarray:
    # The listening interval, falling. Same two notes, opposite direction —
    # that is the whole grammar.
    return _mix(0.46, (0.00, _bell(_E6, 0.30, tau=0.12) * 0.75),
                (0.075, _bell(_A5, 0.36, tau=0.16) * 0.85))


def _cue_error() -> np.ndarray:
    # Two dull beats a semitone apart. Dissonance says "no" without a klaxon.
    beat = _chord((_A2, 116.54), 0.26, tau=0.13, partials=((1.0, 1.0), (2.0, 0.22)))
    return _mix(0.44, (0.00, beat * 0.8), (0.15, beat * 0.6))


def _cue_alert() -> np.ndarray:
    # C5-E5-G5, the most recognisable "look here" in Western music.
    return _mix(0.90, (0.00, _bell(_C5, 0.42, tau=0.18) * 0.8),
                (0.13, _bell(_E5, 0.44, tau=0.18) * 0.8),
                (0.26, _bell(_G5, 0.62, tau=0.24) * 0.9))


def _cue_sleep() -> np.ndarray:
    fall = _sweep(_A4, _E3, 0.58, attack=0.14, release=0.26)
    return _mix(0.70, (0.00, fall * 0.55))


def _cue_powerdown() -> np.ndarray:
    # The boot chord with the top taken off and the root dropping an octave:
    # the same object, closing.
    body = _chord((_A3, _E3, _A2), 1.30, tau=0.62)
    return _mix(1.30, (0.00, body * 0.9))


_BUILDERS = {
    "boot": _cue_boot,
    "wake": _cue_wake,
    "listen": _cue_listen,
    "think": _cue_think,
    "done": _cue_done,
    "error": _cue_error,
    "alert": _cue_alert,
    "sleep": _cue_sleep,
    "powerdown": _cue_powerdown,
}

NAMES = tuple(CUES)


_KNEE = 0.72               # below this the signal is untouched


def _finish(sig: np.ndarray, peak: float) -> np.ndarray:
    """Scale to the authored peak and hand back read-only float32.

    A tanh over the whole signal would quieten every cue even when nothing came
    close to the ceiling, which makes the authored targets a lie. Instead the
    limiter is a soft knee: identity below `_KNEE`, and above it a curve that
    approaches `PEAK` without ever reaching it. Normal cues pass through
    unchanged; a chord whose partials happen to align gets bent, not clipped.
    """
    sig = np.nan_to_num(np.asarray(sig, dtype=np.float64), nan=0.0,
                        posinf=0.0, neginf=0.0)
    current = float(np.max(np.abs(sig))) if sig.size else 0.0
    if current > 0.0:
        sig *= float(peak) / current
    magnitude = np.abs(sig)
    over = magnitude > _KNEE
    if np.any(over):
        room = max(PEAK - _KNEE, 1e-6)
        sig[over] = np.sign(sig[over]) * (
            _KNEE + room * np.tanh((magnitude[over] - _KNEE) / room))
    out = np.clip(sig, -1.0, 1.0).astype(np.float32)
    out.setflags(write=False)
    return out


@lru_cache(maxsize=None)
def render(name: str) -> np.ndarray:
    """The cue as float32 mono at `SR`, exactly `CUES[name][0]` seconds long.

    Read-only and cached: decoding is deterministic, so every call is the same
    object. Raises KeyError for an unknown name rather than inventing silence,
    because a typo that plays nothing is harder to find than one that raises.
    """
    if name not in _BUILDERS:
        raise KeyError(f"unknown cue: {name!r}")
    seconds = CUES[name][0]
    sig = _BUILDERS[name]()
    want = _samples(seconds)
    if sig.shape[0] < want:
        sig = np.pad(sig, (0, want - sig.shape[0]))
    sig = sig[:want]
    return _finish(sig, TARGET[name])


@lru_cache(maxsize=None)
def wav_bytes(name: str) -> bytes:
    """A complete mono 16-bit RIFF file, ready for QSoundEffect.

    In memory rather than written here: this module has no opinion about where
    the disk is. `gui/audio.py` owns the cache directory.
    """
    pcm = np.clip(render(name), -1.0, 1.0)
    pcm = np.round(pcm * 32767.0).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def duration(name: str) -> float:
    return float(CUES[name][0])


def describe() -> str:
    """One line per cue, for a tooltip or a log line."""
    return "\n".join(f"{n:<9} {CUES[n][0]:.2f}s  {CUES[n][1]}" for n in NAMES)


def _self_test() -> None:
    print(f"sound: {len(CUES)} cues at {SR} Hz")
    print(describe())
    for n in NAMES:
        a = render(n)
        peak = float(np.max(np.abs(a)))
        rms = float(np.sqrt(np.mean(a.astype(np.float64) ** 2)))
        print(f"  {n:<9} {a.shape[0] / SR:5.2f}s  peak {peak:.3f}  rms {rms:.3f}  "
              f"{len(wav_bytes(n)) / 1024:6.1f} KB")


if __name__ == "__main__":
    _self_test()
