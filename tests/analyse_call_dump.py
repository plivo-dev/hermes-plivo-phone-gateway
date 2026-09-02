"""Frame-by-frame level and speech-probability profile of a captured call.

PLIVO_VOICE_RAW_DUMP appends the raw 8 kHz L16 exactly as Plivo delivered it,
before any resampling, so this reconstructs what the plugin was given and what
Silero made of it. A per-call mean hides the shape, and the shape is the whole
question when a caller is heard once and then not again.

    ~/Desktop/hermes-agent-fresh/.venv/bin/python tests/analyse_call_dump.py <dump.raw>
"""
import audioop
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from hermes_plivo_voice import audio_utils

FRAME = 320          # 20 ms of 8 kHz mono int16, the size Plivo sends
BUCKET_SECONDS = 1.0


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else None
    if not path or not os.path.exists(path):
        raise SystemExit("pass the path to a raw dump")
    with open(path, "rb") as fh:
        raw = fh.read()
    total = len(raw) / 2 / 8000
    print(f"{path}\n{len(raw)} bytes, {total:.1f}s at 8 kHz, "
          f"overall rms {audioop.rms(raw, 2)}, peak {audioop.max(raw, 2)}\n")

    resampler = audio_utils.Resampler(8000, 16000)
    endpointer = audio_utils.make_endpointer(16000, prob_threshold=0.5)

    per_frame = int(BUCKET_SECONDS / 0.02)
    print(f"{'time':>7} {'rms':>6} {'peak':>6} {'max prob':>9} {'speech frames':>14} "
          f"{'utterances':>11}")
    bucket, probs, utts = bytearray(), [], 0
    t = 0.0
    for i in range(0, len(raw) - FRAME + 1, FRAME):
        frame = raw[i:i + FRAME]
        bucket.extend(frame)
        pcm_stt = resampler.convert(frame)
        if pcm_stt:
            if endpointer.feed(pcm_stt):
                utts += 1
            probs.append(endpointer.last_prob)
        if len(bucket) >= per_frame * FRAME:
            b = bytes(bucket)
            over = sum(1 for p in probs if p >= 0.5)
            print(f"{t:>6.1f}s {audioop.rms(b, 2):>6} {audioop.max(b, 2):>6} "
                  f"{max(probs, default=0):>9.3f} {over:>7}/{len(probs):<6} {utts:>11}")
            bucket, probs, utts = bytearray(), [], 0
            t += BUCKET_SECONDS
    print("\nA row with peak near zero means nothing arrived from the caller in that "
          "second. A healthy peak with a low probability would mean the detector.")


if __name__ == "__main__":
    main()
