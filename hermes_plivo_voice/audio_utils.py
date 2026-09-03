"""Conversion, level normalization, and voice activity detection.

Plivo streams L16 at 8 kHz and Hermes works at its own rate, both raw
little-endian int16 mono, so the path between them is pure resampling with no
codec step. The streaming directions use stateful resamplers so chunk
boundaries do not click.

Endpointing lives here too, and is a streaming decision made frame by frame
while the caller is still talking, which is why the batch speech filter inside
Hermes' transcription cannot serve the purpose. Use :func:`make_endpointer`.
"""

from __future__ import annotations

# Removed from the stdlib in 3.13; the audioop-lts dependency restores it
# under the same module name, so this import is correct on every version.
import audioop
import logging
import os
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

PLIVO_SAMPLE_RATE = 8000  # x-l16;rate=8000
PCM_SAMPLE_WIDTH = 2  # bytes per sample (int16)
MONO = 1


def resample_pcm16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample mono int16 PCM one-shot. Use ``Resampler`` for streaming."""
    if src_rate == dst_rate:
        return pcm
    converted, _ = audioop.ratecv(pcm, PCM_SAMPLE_WIDTH, MONO, src_rate, dst_rate, None)
    return converted


class Resampler:
    """Stateful mono int16 resampler for a continuous stream of chunks.

    Threads the ``audioop.ratecv`` filter state across chunks so chunk
    boundaries do not introduce clicks, and carries a partial sample across them
    for the same reason. One instance per direction per call.

    A chunk is not guaranteed to hold a whole number of samples. A provider
    streaming over HTTP splits wherever the transport happens to break, so a
    16-bit sample can land half in one chunk and half in the next.
    ``audioop.ratecv`` rejects that with "not a whole number of frames", which is
    how the first chunk of every streamed reply used to fail.
    """

    def __init__(self, src_rate: int, dst_rate: int) -> None:
        self.src_rate = src_rate
        self.dst_rate = dst_rate
        self._state = None
        self._tail = b""  # bytes of a sample split across chunks

    def convert(self, pcm: bytes) -> bytes:
        if self._tail:
            pcm = self._tail + pcm
            self._tail = b""
        frame = PCM_SAMPLE_WIDTH * MONO
        extra = len(pcm) % frame
        if extra:
            self._tail = pcm[-extra:]
            pcm = pcm[:-extra]
        if not pcm:
            return b""
        if self.src_rate == self.dst_rate:
            return pcm
        converted, self._state = audioop.ratecv(
            pcm, PCM_SAMPLE_WIDTH, MONO, self.src_rate, self.dst_rate, self._state
        )
        return converted


# --- Level normalization (quiet telephony input -> healthy STT level) ---

def normalize_peak(pcm: bytes, target_peak: int = 9830, max_gain: float = 20.0) -> bytes:
    """Scale mono int16 PCM so its loudest sample reaches ``target_peak``.

    Telephony audio often arrives far below full scale, which starves the
    transcriber and makes it hallucinate. Peak-normalizing before STT lifts a
    quiet utterance to a consistent level while leaving an already-loud one
    essentially untouched, and (unlike a fixed gain) never drives a loud caller
    into hard clipping. ``max_gain`` caps the boost so near-silence is not
    amplified into noise. ``target_peak`` defaults to ~30% of int16 full scale.
    """
    if not pcm:
        return pcm
    peak = audioop.max(pcm, PCM_SAMPLE_WIDTH)
    if peak <= 0:
        return pcm
    factor = min(target_peak / peak, max_gain)
    if factor <= 1.0:
        return pcm
    return audioop.mul(pcm, PCM_SAMPLE_WIDTH, factor)


# --- Voice activity detection and utterance endpointing ---


# Silero v5 processes fixed windows: 512 samples at 16 kHz, 256 at 8 kHz,
# each prepended with a rolling context tail (64 / 32 samples) per the official
# OnnxWrapper — the model input is context + window.
_SILERO_WINDOW = {16000: 512, 8000: 256}
_SILERO_CONTEXT = {16000: 64, 8000: 32}


class Endpointer:
    """Utterance buffering: emits a complete utterance after trailing silence.

    Holds the timing rules shared by every detector, meaning the silence that
    ends a turn, the minimum speech to count as one, and the hard cap on length.
    Deciding whether a frame contains speech is left to a subclass, since the
    only production detector is model-based.
    """

    model_based = False

    def __init__(
        self,
        sample_rate: int,
        *,
        silence_ms: int = 700,
        min_speech_ms: int = 200,
        max_utterance_ms: int = 15000,
    ) -> None:
        self.sample_rate = sample_rate
        self.silence_ms = silence_ms
        self.min_speech_ms = min_speech_ms
        self.max_utterance_ms = max_utterance_ms
        self._buf = bytearray()
        self._in_speech = False
        self._trailing_silence_ms = 0
        self._speech_ms = 0
        self.last_speech_ratio = 0.0  # share of the last utterance that was speech
        self._frames = 0
        self._speech_frames = 0

    def _frame_ms(self, frame: bytes) -> float:
        samples = len(frame) / PCM_SAMPLE_WIDTH
        return (samples / self.sample_rate) * 1000.0 if self.sample_rate else 0.0

    def is_speech(self, frame: bytes) -> bool:
        """Whether this frame contains speech. Implemented by a subclass."""
        raise NotImplementedError

    @property
    def in_speech(self) -> bool:
        """True while an utterance is being accumulated.

        Lets a caller be counted as active during a long turn, without paying
        for a second speech decision on the same frame.
        """
        return self._in_speech

    def reset(self) -> None:
        self._buf.clear()
        self._in_speech = False
        self._trailing_silence_ms = 0
        self._speech_ms = 0
        self._frames = 0
        self._speech_frames = 0

    def feed(self, frame: bytes) -> Optional[bytes]:
        """Feed one PCM frame; return a finished utterance when endpointed."""
        ms = self._frame_ms(frame)
        speech = self.is_speech(frame)
        if self._in_speech or speech:
            self._frames += 1
            if speech:
                self._speech_frames += 1
        if speech:
            self._in_speech = True
            self._buf.extend(frame)
            self._trailing_silence_ms = 0
            self._speech_ms += ms
        elif self._in_speech:
            self._buf.extend(frame)  # keep the trailing silence in the utterance
            self._trailing_silence_ms += ms
            if self._trailing_silence_ms >= self.silence_ms:
                if self._speech_ms >= self.min_speech_ms:
                    return self._flush()
                # A blip shorter than min_speech_ms followed by silence is not a
                # real utterance (a cough or click). Discard it and reset instead
                # of holding the buffer open until the max-utterance hard cap.
                self.reset()
                return None
        # Hard cap so a caller who never pauses still gets transcribed.
        total_ms = (len(self._buf) / PCM_SAMPLE_WIDTH / self.sample_rate) * 1000.0
        if self._in_speech and total_ms >= self.max_utterance_ms:
            return self._flush()
        return None

    def _flush(self) -> bytes:
        utt = bytes(self._buf)
        self.last_speech_ratio = (
            self._speech_frames / self._frames if self._frames else 0.0
        )
        ratio = self.last_speech_ratio
        self.reset()
        self.last_speech_ratio = ratio  # reset() clears the counters, keep the result
        return utt


def _find_silero_model() -> Optional[str]:
    """Locate a Silero VAD ONNX model, preferring the one Hermes already ships.

    Hermes' default speech-to-text uses faster-whisper, which vendors its own
    Silero model and onnxruntime, so on a standard install the model is already on
    disk and nothing needs downloading. Lookup order: an explicit override, then
    faster-whisper's bundled asset, then the ``silero-vad`` package's data file
    (located through find_spec so torch is never imported), then a copy staged
    under the Hermes home directory.
    """
    p = (os.getenv("PLIVO_VOICE_SILERO_MODEL") or "").strip()
    if p and Path(p).is_file():
        return p
    try:
        from faster_whisper.utils import get_assets_path

        assets = Path(get_assets_path())
        for candidate in sorted(assets.glob("silero*.onnx"), reverse=True):
            return str(candidate)
    except Exception:  # pragma: no cover - faster-whisper absent or moved
        pass
    try:
        import importlib.util

        spec = importlib.util.find_spec("silero_vad")
        if spec and spec.origin:
            cand = Path(spec.origin).parent / "data" / "silero_vad.onnx"
            if cand.is_file():
                return str(cand)
    except Exception:  # pragma: no cover
        pass
    cand = Path.home() / ".hermes" / "models" / "silero_vad.onnx"
    if cand.is_file():
        return str(cand)
    return None


class SileroEndpointer(Endpointer):
    """Silero-VAD endpointer: same state machine, neural ``is_speech``.

    Reuses the parent's utterance state machine (trailing-silence endpointing,
    min-speech discard, max-utterance cap) and replaces only the per-frame
    speech decision with the Silero model's speech probability. Incoming
    frames are re-buffered internally to the model's fixed window size, and
    the last window's decision holds between windows.

    The recurrent state is dropped after an unbroken stretch of quiet, which is
    what silero-vad's own ``reset_states()`` exists for. Measured on a captured
    call whose caller peaked at 2.3% of full scale, feeding the model that call's
    own near-silence steadily blinded it to the same seven seconds of speech:

        silence first   max probability   frames over threshold   heard
             0s              0.875              40 of 350          yes
             4s              0.768              29 of 350          yes
             8s              0.730              22 of 350          yes
            12s              0.560               8 of 350          no
            18s              0.245               0 of 350          no

    That call transcribed two utterances in its first six seconds and then heard
    nothing for the remaining forty-five, while media frames kept arriving.
    """

    model_based = True

    def __init__(
        self,
        sample_rate: int,
        *,
        prob_threshold: float = 0.5,
        silence_ms: int = 700,
        min_speech_ms: int = 200,
        max_utterance_ms: int = 15000,
        quiet_reset_ms: int = 5000,
        model_path: Optional[str] = None,
    ) -> None:
        if sample_rate not in _SILERO_WINDOW:
            raise ValueError(f"Silero VAD supports 8000/16000 Hz, not {sample_rate}")
        super().__init__(
            sample_rate,
            silence_ms=silence_ms,
            min_speech_ms=min_speech_ms,
            max_utterance_ms=max_utterance_ms,
        )
        # Imported here rather than at module scope so numpy and onnxruntime
        # stay optional; only the Silero path needs them.
        import numpy as np
        import onnxruntime as ort

        path = model_path or _find_silero_model()
        if not path:
            raise FileNotFoundError(
                "silero_vad.onnx not found (set PLIVO_VOICE_SILERO_MODEL, "
                "pip install silero-vad, or place it at ~/.hermes/models/)"
            )
        self.prob_threshold = float(prob_threshold)
        self._np = np
        so = ort.SessionOptions()
        so.log_severity_level = 3
        self._sess = ort.InferenceSession(path, so, providers=["CPUExecutionProvider"])
        # v5 takes {input, state, sr}; the v6 model faster-whisper ships takes
        # {input, h, c}. Detect which and keep the recurrent state across frames
        # either way, which is what makes streaming detection accurate.
        self._inputs = {i.name for i in self._sess.get_inputs()}
        self._v6 = "h" in self._inputs and "c" in self._inputs
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._ctx = np.zeros(_SILERO_CONTEXT[sample_rate], dtype=np.float32)
        self._win_bytes = _SILERO_WINDOW[sample_rate] * PCM_SAMPLE_WIDTH
        self._pending = bytearray()
        self._last_speech = False
        self.last_prob = 0.0
        self._window_ms = (_SILERO_WINDOW[sample_rate] / sample_rate) * 1000.0
        self._quiet_reset_ms = float(quiet_reset_ms)
        self._quiet_ms = 0.0

    def is_speech(self, frame: bytes) -> bool:
        """Model-based decision, updated once per full model window."""
        if not frame:
            return False
        self._pending.extend(frame)
        np = self._np
        while len(self._pending) >= self._win_bytes:
            window = bytes(self._pending[: self._win_bytes])
            del self._pending[: self._win_bytes]
            x = np.frombuffer(window, dtype=np.int16).astype(np.float32) / 32768.0
            x = np.concatenate([self._ctx, x])  # rolling context + window
            self._ctx = x[-len(self._ctx):]
            if self._v6:
                out, self._h, self._c = self._sess.run(
                    None, {"input": x[np.newaxis, :], "h": self._h, "c": self._c}
                )
            else:
                out, self._state = self._sess.run(
                    None,
                    {
                        "input": x[np.newaxis, :],
                        "state": self._state,
                        "sr": np.array(self.sample_rate, dtype=np.int64),
                    },
                )
            # Output shape differs between model versions (scalar, (1,), or
            # (1, 1)), so flatten before reading the probability.
            self.last_prob = float(np.asarray(out).reshape(-1)[0])
            self._last_speech = self.last_prob >= self.prob_threshold
            if self._last_speech:
                self._quiet_ms = 0.0
            else:
                self._quiet_ms += self._window_ms
                if self._quiet_ms >= self._quiet_reset_ms:
                    self._reset_model_state()
        return self._last_speech

    def _reset_model_state(self) -> None:
        """Drop the recurrent state so a quiet line does not deafen the model.

        Only reached after an unbroken stretch of quiet, so no utterance is in
        progress and there is no context worth keeping. The threshold is well
        above the 700 ms that ends a turn and above an ordinary conversational
        pause, so this fires when the line has genuinely gone quiet.
        """
        np = self._np
        self._state = np.zeros((2, 1, 128), dtype=np.float32)
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._ctx = np.zeros(len(self._ctx), dtype=np.float32)
        self._quiet_ms = 0.0
        logger.debug(
            "[plivo_voice] voice activity state reset after %.0fs of quiet",
            self._quiet_reset_ms / 1000.0,
        )

    def reset(self) -> None:
        super().reset()
        # Keep the model state across utterances within a call: Silero's
        # recurrent state models the ongoing audio stream, not one utterance.
        # The quiet-stretch reset above is the one case where it is dropped.


SILERO_HINT = (
    "the Silero voice activity model could not be loaded. It normally comes from the "
    "faster-whisper package that Hermes' speech-to-text installs. Install the extra with "
    "pip install 'hermes-plivo-phone-gateway[silero]', or point PLIVO_VOICE_SILERO_MODEL at a "
    "Silero ONNX file."
)


def make_endpointer(
    sample_rate: int,
    *,
    prob_threshold: float = 0.5,
    silence_ms: int = 700,
    min_speech_ms: int = 200,
    max_utterance_ms: int = 15000,
    quiet_reset_ms: int = 5000,
) -> "SileroEndpointer":
    """Return the Silero endpointer, or raise.

    There is deliberately no fallback. A loudness threshold treats any noise on
    the line as speech, which cuts callers off and fires barge-in against room
    noise, and it does so quietly. A call served that way looks like the plugin
    working badly rather than a missing model, so this fails instead.
    """
    try:
        ep = SileroEndpointer(
            sample_rate,
            prob_threshold=prob_threshold,
            silence_ms=silence_ms,
            min_speech_ms=min_speech_ms,
            max_utterance_ms=max_utterance_ms,
            quiet_reset_ms=quiet_reset_ms,
        )
    except Exception as exc:
        raise RuntimeError(f"[plivo_voice] {SILERO_HINT} ({exc})") from exc
    logger.info("[plivo_voice] VAD: Silero (onnx) at %d Hz", sample_rate)
    return ep
