"""Does the caller's audio level decide whether Silero hears them?

Motivated by a live call on 2026-08-27 where "Hello." was transcribed and the
next 41 seconds of speech produced no utterance at all. Frames kept arriving at
50 per second for the whole call, so the audio never stopped. The one number
that differed from the calls that worked was the level, at rms_max 1226 against
9187 to 12507 on every successful multi-turn call.

The plugin peak-normalizes an utterance before speech-to-text but not before
voice activity detection, so Silero decides on the raw telephony level. This
replays one sentence through the real resampler and the real endpointer at a
range of levels and reports what Silero actually says at each one.

Run with the Hermes venv:
    ~/Desktop/hermes-agent-fresh/.venv/bin/python tests/vad_level_sensitivity.py
"""
import asyncio
import audioop
import os
import statistics
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hermes_plivo_voice import audio_utils
from hermes_plivo_voice.adapter import decode_to_pcm8k

SENTENCE = "Can you tell me how to create a Google account for my daughter please."
PLIVO_FRAME_BYTES = 320  # 20 ms of 8 kHz mono int16, the size Plivo sends


def speech_at_8k() -> bytes:
    """One synthesized sentence as 8 kHz mono int16, the format Plivo streams."""
    from tools.tts_tool import text_to_speech_tool

    with tempfile.TemporaryDirectory() as tmp:
        out = os.path.join(tmp, "s.mp3")
        text_to_speech_tool(text=SENTENCE, output_path=out)
        return asyncio.run(decode_to_pcm8k(out))


def scaled_to_rms(pcm: bytes, target_rms: int) -> bytes:
    current = audioop.rms(pcm, 2)
    if current <= 0:
        raise SystemExit("the synthesized sample is silent")
    return audioop.mul(pcm, 2, target_rms / current)


def replay(pcm8k: bytes):
    """Feed the sample through the real chain exactly as a call does."""
    resampler = audio_utils.Resampler(8000, 16000)
    endpointer = audio_utils.make_endpointer(16000, prob_threshold=0.5)
    probs, utterances = [], []
    for i in range(0, len(pcm8k), PLIVO_FRAME_BYTES):
        pcm_stt = resampler.convert(pcm8k[i:i + PLIVO_FRAME_BYTES])
        if not pcm_stt:
            continue
        utt = endpointer.feed(pcm_stt)
        probs.append(endpointer.last_prob)
        if utt:
            utterances.append(len(utt))
    # Trailing silence, so a held utterance is endpointed rather than lost.
    silence = b"\x00" * PLIVO_FRAME_BYTES
    for _ in range(60):
        utt = endpointer.feed(resampler.convert(silence))
        if utt:
            utterances.append(len(utt))
    return probs, utterances


def main() -> None:
    pcm = speech_at_8k()
    print(f"sample: {len(pcm)} bytes at 8 kHz, {len(pcm) / 2 / 8000:.1f}s, "
          f"rms {audioop.rms(pcm, 2)}, peak {audioop.max(pcm, 2)}")
    print()
    print(f"{'target rms':>10} {'%FS':>6} {'max prob':>9} {'frames>=0.5':>12} "
          f"{'mean prob':>10} {'utterances':>11}")
    for target in (12507, 9187, 6000, 3000, 1500, 1226, 800, 500):
        probs, utts = replay(scaled_to_rms(pcm, target))
        over = sum(1 for p in probs if p >= 0.5)
        print(f"{target:>10} {target / 32768 * 100:>5.1f}% {max(probs):>9.3f} "
              f"{over:>6}/{len(probs):<5} {statistics.mean(probs):>10.3f} "
              f"{len(utts):>11}")
    print()
    print("1226 was the level of the failing call. 9187 to 12507 were the calls "
          "that held a conversation.")


if __name__ == "__main__":
    main()
