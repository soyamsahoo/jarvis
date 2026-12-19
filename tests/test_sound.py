"""core/sound.py — the palette itself, not the speakers.

Qt plays the cues; this covers the half that decides what they are. The
properties worth pinning are the ones a listener would notice immediately if
they broke: a cue that ends on a non-zero sample clicks, a cue that clips
distorts, a palette where the thinking tick is as loud as the boot chord is a
smoke alarm, and a cue that is not deterministic cannot be cached.
"""
from __future__ import annotations

import io
import unittest
import wave

import numpy as np

from core import sound


class ShapeTests(unittest.TestCase):
    def test_every_cue_has_a_description_and_a_length(self) -> None:
        self.assertEqual(set(sound.CUES), set(sound.NAMES))
        for name in sound.NAMES:
            seconds, meaning = sound.CUES[name]
            self.assertGreater(seconds, 0.0, name)
            self.assertTrue(meaning.strip(), name)

    def test_render_returns_exactly_the_authored_length(self) -> None:
        for name in sound.NAMES:
            data = sound.render(name)
            self.assertEqual(data.shape[0], int(round(sound.SR * sound.CUES[name][0])),
                             name)

    def test_render_is_mono_float32(self) -> None:
        data = sound.render("listen")
        self.assertEqual(data.ndim, 1)
        self.assertEqual(data.dtype, np.float32)

    def test_unknown_cue_raises_instead_of_playing_silence(self) -> None:
        with self.assertRaises(KeyError):
            sound.render("nope")

    def test_duration_matches_the_metadata(self) -> None:
        for name in sound.NAMES:
            self.assertAlmostEqual(sound.duration(name), sound.CUES[name][0], places=6)


class LevelTests(unittest.TestCase):
    def test_nothing_clips_or_contains_a_nan(self) -> None:
        for name in sound.NAMES:
            data = sound.render(name)
            self.assertTrue(np.all(np.isfinite(data)), name)
            self.assertLessEqual(float(np.max(np.abs(data))), sound.PEAK + 1e-6, name)

    def test_each_cue_reaches_its_authored_loudness(self) -> None:
        # The limiter is a soft knee, so a cue that never crosses it lands on
        # its target exactly. This is what makes the volume slider mean the
        # same thing for every cue.
        for name in sound.NAMES:
            peak = float(np.max(np.abs(sound.render(name))))
            self.assertAlmostEqual(peak, sound.TARGET[name], delta=0.02, msg=name)

    def test_quiet_cues_are_quieter_than_loud_ones(self) -> None:
        peak = {n: float(np.max(np.abs(sound.render(n)))) for n in sound.NAMES}
        self.assertGreater(peak["boot"], peak["listen"])
        self.assertGreater(peak["listen"], peak["think"])
        self.assertGreater(peak["alert"], peak["think"])
        self.assertLessEqual(peak["think"], 0.2)

    def test_every_cue_starts_and_ends_at_silence(self) -> None:
        # A buffer that begins or ends mid-waveform is a click, which is the
        # one artefact that makes a UI sound feel cheap.
        for name in sound.NAMES:
            data = sound.render(name)
            self.assertLess(abs(float(data[0])), 0.02, f"{name} start")
            self.assertLess(abs(float(data[-1])), 0.02, f"{name} end")


class DeterminismTests(unittest.TestCase):
    def test_render_is_cached_and_identical(self) -> None:
        self.assertIs(sound.render("boot"), sound.render("boot"))
        self.assertEqual(sound.wav_bytes("boot"), sound.wav_bytes("boot"))

    def test_no_two_cues_are_the_same_audio(self) -> None:
        blobs = {n: sound.wav_bytes(n) for n in sound.NAMES}
        self.assertEqual(len(set(blobs.values())), len(blobs))

    def test_cues_are_read_only(self) -> None:
        data = sound.render("done")
        with self.assertRaises(ValueError):
            data[0] = 1.0


class WavTests(unittest.TestCase):
    def test_the_file_is_a_valid_mono_pcm_wav(self) -> None:
        blob = sound.wav_bytes("alert")
        with wave.open(io.BytesIO(blob), "rb") as w:
            self.assertEqual(w.getnchannels(), 1)
            self.assertEqual(w.getsampwidth(), 2)
            self.assertEqual(w.getframerate(), sound.SR)
            frames = w.getnframes()
        self.assertEqual(frames, sound.render("alert").shape[0])
        self.assertGreater(len(blob), frames * 2)   # plus the RIFF header

    def test_the_encoded_pcm_never_clips(self) -> None:
        blob = sound.wav_bytes("boot")
        with wave.open(io.BytesIO(blob), "rb") as w:
            raw = w.readframes(w.getnframes())
        pcm = np.frombuffer(raw, dtype=np.int16)
        self.assertLessEqual(int(np.max(np.abs(pcm.astype(np.int32)))), 32767)
        self.assertGreater(int(np.max(np.abs(pcm.astype(np.int32)))), 1000)


class DescriptionTests(unittest.TestCase):
    def test_describe_lists_every_cue_once(self) -> None:
        text = sound.describe()
        for name in sound.NAMES:
            self.assertEqual(text.count(f"{name:<9}"), 1, name)


if __name__ == "__main__":
    unittest.main()
