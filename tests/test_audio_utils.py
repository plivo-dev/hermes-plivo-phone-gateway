"""Tests for the audio conversion layer (pure, no Hermes/Plivo needed)."""

import math
import struct
import unittest
from unittest.mock import patch

from hermes_plivo_voice import audio_utils

RATE = 8000


def _sine_pcm16(rate: int, seconds: float, freq: float = 440.0, amp: int = 12000) -> bytes:
    n = int(rate * seconds)
    return b"".join(
        struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / rate))) for i in range(n)
    )


def _rms(pcm: bytes) -> float:
    if not pcm:
        return 0.0
    vals = struct.unpack("<%dh" % (len(pcm) // 2), pcm)
    return math.sqrt(sum(v * v for v in vals) / len(vals))


def _frame(ms: int, amp: int, freq: float = 300.0) -> bytes:
    n = int(RATE * ms / 1000)
    return b"".join(
        struct.pack("<h", int(amp * math.sin(2 * math.pi * freq * i / RATE))) for i in range(n)
    )


class ResamplingTests(unittest.TestCase):
    def test_resample_changes_length_proportionally(self):
        pcm8k = _sine_pcm16(8000, 0.1)
        up = audio_utils.resample_pcm16(pcm8k, 8000, 24000)
        # ~3x the samples (allow a small edge tolerance from the filter).
        self.assertLess(abs(len(up) - len(pcm8k) * 3), 8 * audio_utils.PCM_SAMPLE_WIDTH)
        down = audio_utils.resample_pcm16(up, 24000, 8000)
        self.assertLess(abs(len(down) - len(pcm8k)), 8 * audio_utils.PCM_SAMPLE_WIDTH)

    def test_full_plivo_hermes_chain_preserves_signal(self):
        """TTS PCM at 24k down to Plivo 8k and back up to the STT rate."""
        tts = _sine_pcm16(24000, 0.1)
        plivo8k = audio_utils.resample_pcm16(tts, 24000, audio_utils.PLIVO_SAMPLE_RATE)
        # 24k -> 8k is a third of the samples.
        self.assertLess(abs(len(plivo8k) - len(tts) // 3), 16 * audio_utils.PCM_SAMPLE_WIDTH)
        stt_pcm = audio_utils.resample_pcm16(plivo8k, audio_utils.PLIVO_SAMPLE_RATE, 16000)
        self.assertGreater(_rms(stt_pcm), 0, "signal did not survive the chain")

    def test_streaming_resampler_matches_oneshot_length(self):
        pcm8k = _sine_pcm16(8000, 0.2)
        r = audio_utils.Resampler(8000, 24000)
        # Feed two halves; the total should track the one-shot within tolerance.
        half = len(pcm8k) // 2
        half -= half % audio_utils.PCM_SAMPLE_WIDTH
        streamed = r.convert(pcm8k[:half]) + r.convert(pcm8k[half:])
        oneshot = audio_utils.resample_pcm16(pcm8k, 8000, 24000)
        self.assertLess(
            abs(len(streamed) - len(oneshot)), 16 * audio_utils.PCM_SAMPLE_WIDTH
        )

    def test_matching_rates_pass_through_untouched(self):
        pcm = _sine_pcm16(8000, 0.05)
        self.assertEqual(audio_utils.resample_pcm16(pcm, 8000, 8000), pcm)
        self.assertEqual(audio_utils.Resampler(8000, 8000).convert(pcm), pcm)


class NormalizePeakTests(unittest.TestCase):
    def test_quiet_input_is_lifted_to_the_target_peak(self):
        quiet = _sine_pcm16(8000, 0.1, amp=1000)
        normed = audio_utils.normalize_peak(quiet, target_peak=9830)
        peak = max(abs(v) for v in struct.unpack("<%dh" % (len(normed) // 2), normed))
        self.assertTrue(9000 < peak <= 10200, f"peak was {peak}")

    def test_loud_input_is_left_untouched(self):
        loud = _sine_pcm16(8000, 0.1, amp=30000)
        self.assertEqual(audio_utils.normalize_peak(loud, target_peak=9830), loud)

    def test_near_silence_is_not_amplified_into_noise(self):
        silence = b"\x00\x00" * 800
        self.assertEqual(audio_utils.normalize_peak(silence, target_peak=9830), silence)


class _EnergyEndpointer(audio_utils.Endpointer):
    """A loudness detector, for exercising the base class timing logic only.

    Production has no energy path: `make_endpointer` returns Silero or raises,
    because a threshold reads room noise as speech. The buffering, silence and
    minimum-speech rules still need testing without loading a model, so this
    supplies the one method the base class leaves abstract.
    """

    def __init__(self, sample_rate, *, threshold=500, **kwargs):
        super().__init__(sample_rate, **kwargs)
        self.threshold = threshold

    def is_speech(self, frame: bytes) -> bool:
        import audioop

        if not frame:
            return False
        return audioop.rms(frame, audio_utils.PCM_SAMPLE_WIDTH) >= self.threshold


class EndpointerTests(unittest.TestCase):
    def test_silence_alone_never_endpoints(self):
        ep = _EnergyEndpointer(RATE)
        for _ in range(20):
            self.assertIsNone(ep.feed(_frame(20, amp=0)))

    def test_speech_then_silence_emits_one_utterance(self):
        ep = _EnergyEndpointer(RATE, threshold=500, silence_ms=200, min_speech_ms=100)
        for _ in range(20):  # 400 ms of speech
            self.assertIsNone(ep.feed(_frame(20, amp=12000)))
        # Trailing silence crosses the 200 ms endpoint.
        results = [ep.feed(_frame(20, amp=0)) for _ in range(20)]
        emitted = [r for r in results if r is not None]
        self.assertEqual(len(emitted), 1)
        # The utterance holds the speech plus trailing silence.
        self.assertGreater(len(emitted[0]), RATE * 0.3 * 2)

    def test_is_speech_threshold(self):
        ep = _EnergyEndpointer(RATE, threshold=500)
        self.assertTrue(ep.is_speech(_frame(20, amp=12000)))
        self.assertFalse(ep.is_speech(_frame(20, amp=0)))

    def test_max_utterance_cap_emits_without_pause(self):
        ep = _EnergyEndpointer(
            RATE, threshold=500, silence_ms=5000, max_utterance_ms=300
        )
        out = None
        for _ in range(40):  # continuous speech, never pausing
            out = ep.feed(_frame(20, amp=12000))
            if out is not None:
                break
        self.assertIsNotNone(out, "the hard cap did not force an emit")

    def test_endpointer_reports_the_speech_share_of_an_utterance(self):
        """A clip that was mostly not speech can then be dropped before recognition.

        Speech recognition invents text when handed a clip with little speech in
        it, seen on a live call as a sentence that was never spoken.
        """
        ep = _EnergyEndpointer(16000, threshold=100, silence_ms=400, min_speech_ms=100)
        loud = b"\x00\x20" * 320   # one 20 ms frame of "speech"
        quiet = b"\x00\x00" * 320  # one 20 ms frame of silence
        for _ in range(10):
            ep.feed(loud)
        utterance = None
        for _ in range(40):
            utterance = ep.feed(quiet) or utterance
        self.assertTrue(utterance, "expected an utterance after trailing silence")
        self.assertTrue(0.0 < ep.last_speech_ratio <= 1.0)
        self.assertGreater(
            ep.last_speech_ratio, 0.2, "a mostly-speech clip must pass the gate"
        )


if __name__ == "__main__":
    unittest.main()


class NoEnergyFallbackTests(unittest.TestCase):
    """Voice activity detection has to be model-based or fail.

    A loudness threshold reads any noise on the line as speech, so it cuts
    callers off and fires barge-in against room noise. It used to engage on a
    warning alone, which made a missing model look like a badly behaved plugin.
    """

    def test_make_endpointer_raises_rather_than_degrading(self):
        boom = RuntimeError("no onnxruntime")
        with (
            patch.object(audio_utils, "SileroEndpointer", side_effect=boom),
            self.assertRaises(RuntimeError) as caught,
        ):
            audio_utils.make_endpointer(16000)
        self.assertIn("Silero", str(caught.exception))

    def test_the_error_names_both_escape_hatches(self):
        with (
            patch.object(audio_utils, "SileroEndpointer", side_effect=RuntimeError("x")),
            self.assertRaises(RuntimeError) as caught,
        ):
            audio_utils.make_endpointer(16000)
        msg = str(caught.exception)
        self.assertIn("PLIVO_VOICE_SILERO_MODEL", msg)
        self.assertIn("hermes-plivo-phone-gateway[silero]", msg)

    def test_make_endpointer_takes_no_energy_threshold(self):
        """The argument is gone, so a caller cannot reintroduce the old path."""
        import inspect

        params = inspect.signature(audio_utils.make_endpointer).parameters
        self.assertNotIn("energy_threshold", params)

    def test_a_working_model_yields_a_model_based_endpointer(self):
        ep = audio_utils.make_endpointer(16000)
        self.assertTrue(getattr(ep, "model_based", False))


class OddLengthChunkTests(unittest.TestCase):
    """A streamed chunk need not hold a whole number of samples.

    A provider streaming over HTTP splits wherever the transport breaks, so a
    16-bit sample lands half in one chunk and half in the next. audioop.ratecv
    rejects that with "not a whole number of frames", which is what killed the
    first chunk of every streamed reply and left the caller in silence.
    """

    def test_an_odd_length_chunk_does_not_raise(self):
        r = audio_utils.Resampler(24000, 8000)
        r.convert(b"\x11" * 179)  # the exact size seen on a live call

    def test_the_split_sample_is_carried_not_dropped(self):
        """Two odd chunks must yield the same audio as one joined even chunk."""
        pcm = bytes(range(256)) * 8  # 2048 bytes, deterministic
        split = 179
        a = audio_utils.Resampler(24000, 8000)
        piecewise = a.convert(pcm[:split]) + a.convert(pcm[split:])
        b = audio_utils.Resampler(24000, 8000)
        whole = b.convert(pcm)
        self.assertEqual(len(piecewise), len(whole))
        self.assertEqual(piecewise, whole)

    def test_a_single_stray_byte_yields_nothing_and_is_kept(self):
        r = audio_utils.Resampler(24000, 8000)
        self.assertEqual(r.convert(b"\x07"), b"")
        self.assertEqual(r._tail, b"\x07")
        out = r.convert(b"\x08" + b"\x00" * 62)
        self.assertTrue(out, "the held byte was never flushed")

    def test_equal_rates_also_hold_a_partial_sample(self):
        r = audio_utils.Resampler(8000, 8000)
        self.assertEqual(r.convert(b"\x01\x02\x03"), b"\x01\x02")
        self.assertEqual(r.convert(b"\x04"), b"\x03\x04")


class QuietStretchResetsTheModelTests(unittest.TestCase):
    """A quiet line must not deafen the detector to the next thing said.

    From a captured call on 2026-08-27 whose caller peaked at 2.3% of full
    scale. Two utterances were transcribed in the first six seconds and nothing
    at all for the remaining forty-five, while media frames kept arriving at
    fifty a second. Replaying that call's own near-silence into the model before
    the same seven seconds of speech degraded it monotonically, from 0.875 max
    probability with no preceding silence to 0.245 after eighteen seconds, and
    the break fell between eight and twelve seconds. The shipped threshold of
    five seconds sits inside the range that still worked.

    The observable here is that the reset runs, not that the tensors are zero
    afterwards. Any window fed after a reset regenerates non-zero state, so
    checking for zeros passes or fails on timing rather than on behaviour, and
    it made one of these tests pass vacuously.
    """

    # 512 samples at 16 kHz is one model window, so one call is one decision.
    WINDOW = b"".join(
        int(200 * ((i % 32) - 16) / 16).to_bytes(2, "little", signed=True)
        for i in range(512)
    )
    SILENCE = b"\x00" * 1024
    WINDOW_MS = 32.0

    def _endpointer(self, **kw):
        # Only a missing model earns a skip. Catching everything turned a
        # make_endpointer that did not forward quiet_reset_ms into three silent
        # skips, and the suite reported OK while testing nothing.
        try:
            return audio_utils.make_endpointer(16000, **kw)
        except RuntimeError as exc:  # pragma: no cover - model absent
            self.skipTest(f"Silero model unavailable: {exc}")

    def _count_resets(self, ep, windows):
        resets = []
        real = ep._reset_model_state

        def spy():
            resets.append(ep._quiet_ms)
            real()

        ep._reset_model_state = spy
        for frame in windows:
            ep.is_speech(frame)
        return resets

    @staticmethod
    def _active_state(ep):
        """Whichever recurrent tensors this model version actually uses."""
        return [ep._h, ep._c] if ep._v6 else [ep._state]

    def test_a_long_quiet_stretch_resets_the_model_state(self):
        ep = self._endpointer(quiet_reset_ms=1000)
        # 1000 ms at 32 ms a window is 32 windows, so 40 crosses it exactly once.
        resets = self._count_resets(ep, [self.SILENCE] * 40)
        self.assertEqual(len(resets), 1, "a quiet line kept its stale state")
        self.assertGreaterEqual(resets[0], 1000.0)

    def test_it_does_not_reset_before_its_own_threshold(self):
        ep = self._endpointer(quiet_reset_ms=100000)
        resets = self._count_resets(ep, [self.SILENCE] * 40)
        self.assertEqual(resets, [], "reset before the threshold had elapsed")

    def test_the_reset_zeroes_the_recurrent_tensors(self):
        ep = self._endpointer()
        for _ in range(10):
            ep.is_speech(self.WINDOW)
        self.assertTrue(
            any(t.any() for t in self._active_state(ep)),
            "the model state never became non-zero, so this proves nothing",
        )
        ep._reset_model_state()
        self.assertTrue(
            all(not t.any() for t in self._active_state(ep)),
            "the reset left recurrent state behind",
        )
        self.assertFalse(ep._ctx.any(), "the rolling context survived the reset")
        self.assertEqual(ep._quiet_ms, 0.0)

    def _with_probability(self, ep, prob):
        """Force the model's verdict, so the clock is what is under test.

        Synthetic audio is not reliably speech to Silero, and a test that sets
        _quiet_ms itself and then asserts the value it set proves nothing.
        """
        def fake_run(_names, feeds):
            out = ep._np.array([[prob]], dtype=ep._np.float32)
            if ep._v6:
                return out, feeds["h"], feeds["c"]
            return out, feeds["state"]

        ep._sess.run = fake_run

    def test_speech_restarts_the_quiet_clock(self):
        """A caller who keeps talking must never lose the model's context."""
        ep = self._endpointer(quiet_reset_ms=1000)
        self._with_probability(ep, 0.05)
        for _ in range(20):
            ep.is_speech(self.SILENCE)
        self.assertGreater(ep._quiet_ms, 0.0, "the quiet clock never advanced")
        self._with_probability(ep, 0.95)
        ep.is_speech(self.WINDOW)
        self.assertEqual(ep._quiet_ms, 0.0, "speech did not clear the quiet clock")

    def test_a_talking_caller_never_reaches_the_reset(self):
        ep = self._endpointer(quiet_reset_ms=1000)
        resets = []
        ep._reset_model_state = lambda: resets.append(1)
        # Alternating speech and quiet, for far longer than the threshold.
        for i in range(400):
            self._with_probability(ep, 0.95 if i % 2 else 0.05)
            ep.is_speech(self.WINDOW)
        self.assertEqual(resets, [], "reset fired while the caller kept talking")

    def test_an_unbroken_quiet_stretch_reaches_the_reset(self):
        ep = self._endpointer(quiet_reset_ms=1000)
        self._with_probability(ep, 0.05)
        resets = []
        real = ep._reset_model_state
        ep._reset_model_state = lambda: (resets.append(1), real())[1]
        for _ in range(40):
            ep.is_speech(self.SILENCE)
        self.assertEqual(len(resets), 1)

    def test_the_default_threshold_is_the_measured_one(self):
        self.assertEqual(self._endpointer()._quiet_reset_ms, 5000.0)

    def test_the_utterance_level_reset_leaves_the_model_state_alone(self):
        """Silero's state models the stream, so one finished turn must not clear it."""
        ep = self._endpointer()
        for _ in range(10):
            ep.is_speech(self.WINDOW)
        before = [t.copy() for t in self._active_state(ep)]
        ep.reset()
        for got, want in zip(self._active_state(ep), before, strict=True):
            self.assertTrue((got == want).all(), "reset() wiped the model state")
