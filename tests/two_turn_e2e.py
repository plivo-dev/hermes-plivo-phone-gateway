"""Can the caller be heard again after the agent has spoken?

Reproduces the live failure of 2026-08-27 13:19, where "Hello." was transcribed
and answered, and then forty-one seconds of further speech produced no utterance
at all while media frames kept arriving at fifty a second.

The single-turn harness could not see this, because it stops sending inbound
audio while it listens for the reply. A real call never stops. This one streams
inbound frames continuously for the whole call, in a task of its own, so turn two
arrives under the same conditions as turn one.

The delivery path is the variable under test. The call that worked used
begin_streaming_tts, and the call that failed used the whole-file send_voice path,
so run this against a gateway with PLIVO_VOICE_STREAMING_TTS both unset and set.

    PLIVO_VOICE_PUBLIC_URL=<the running gateway's public base> \
    ~/Desktop/hermes-agent-fresh/.venv/bin/python tests/two_turn_e2e.py
"""
import asyncio
import base64
import json
import os
import pathlib
import re
import subprocess
import sys
import time

import aiohttp
import edge_tts

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from hermes_plivo_voice import utils as signature

PORT = os.environ.get("PLIVO_VOICE_WS_PORT", "8791")
LOCAL = f"127.0.0.1:{PORT}"
PUBLIC = os.environ.get("PLIVO_VOICE_PUBLIC_URL", "https://ws-audit.example.invalid")
PUBLIC_WS = PUBLIC.replace("https://", "wss://").replace("http://", "ws://")
ANSWER = f"http://{LOCAL}/plivo/voice/answer"
RUN_ID = str(int(time.time()))

# One clause each. Two sentences get correctly split by the endpointer and the
# second half then lands on top of the agent's reply as a genuine barge-in.
TURN_ONE = "Hello there"
TURN_TWO = "What is the capital city of France"


def _auth_token() -> str:
    for line in (pathlib.Path.home() / ".hermes/.env").read_text().splitlines():
        if line.startswith("PLIVO_AUTH_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""


AUTH_TOKEN = _auth_token()


async def synth_pcm8k(text: str) -> bytes:
    mp3 = f"/tmp/two_turn_{RUN_ID}_{abs(hash(text))}.mp3"
    await edge_tts.Communicate(text, "en-US-AriaNeural").save(mp3)
    p = subprocess.run(
        ["ffmpeg", "-v", "quiet", "-i", mp3, "-ac", "1", "-ar", "8000",
         "-f", "s16le", "-"],
        capture_output=True, check=True,
    )
    os.unlink(mp3)
    return p.stdout


async def fetch_stream_url(sess):
    params = {"CallUUID": f"twoturn-{RUN_ID}", "From": "+919448678165",
              "To": "+912269124278"}
    nonce = "twoturn-nonce-1"
    sig = signature.compute_v3_signature(
        f"{PUBLIC}/plivo/voice/answer", params, nonce, AUTH_TOKEN)
    async with sess.post(ANSWER, data=params, headers={
            "X-Plivo-Signature-V3": sig,
            "X-Plivo-Signature-V3-Nonce": nonce}) as r:
        body = await r.text()
        print(f"  answer POST -> HTTP {r.status}")
        if r.status != 200:
            raise SystemExit(f"answer rejected: {body[:200]}")
    url = re.search(r">(wss?://[^<]+)<", body).group(1)
    return url.replace(PUBLIC_WS, f"ws://{LOCAL}")


class Caller:
    """Streams inbound media for the whole call, the way a phone line does."""

    def __init__(self, ws, sid):
        self.ws, self.sid = ws, sid
        self.seq = 2
        self.queue = bytearray()
        self.sent = 0
        self.stop = False

    async def run(self):
        silence = b"\x00\x00" * 160
        while not self.stop:
            if len(self.queue) >= 320:
                chunk = bytes(self.queue[:320])
                del self.queue[:320]
            else:
                chunk = silence
            await self.ws.send_str(json.dumps({
                "event": "media", "sequenceNumber": self.seq, "streamId": self.sid,
                "media": {"payload": base64.b64encode(chunk).decode()},
            }))
            self.seq += 1
            self.sent += 1
            await asyncio.sleep(0.02)

    def say(self, pcm: bytes):
        self.queue.extend(pcm)


async def main() -> None:
    one, two = await synth_pcm8k(TURN_ONE), await synth_pcm8k(TURN_TWO)
    print(f"turn one: {len(one)/2/8000:.2f}s   turn two: {len(two)/2/8000:.2f}s")

    async with aiohttp.ClientSession() as s:
        ws_url = await fetch_stream_url(s)
        async with s.ws_connect(ws_url, protocols=["audio.drachtio.org"]) as ws:
            sid = f"twoturn-stream-{RUN_ID}"
            await ws.send_str(json.dumps({
                "event": "start", "sequenceNumber": 1,
                "start": {"callId": f"twoturn-{RUN_ID}", "streamId": sid,
                          "tracks": ["inbound"],
                          "mediaFormat": {"encoding": "audio/x-l16",
                                          "sampleRate": 8000}},
            }))
            caller = Caller(ws, sid)
            pump = asyncio.create_task(caller.run())

            replies = [0, 0]          # playAudio frame count per turn
            audio_bytes = [0, 0]
            turn = 0
            spoke_two_at = None
            caller.say(one)
            print("\n--- turn one spoken, streaming silence and listening ---")
            t0 = time.monotonic()
            last_audio = None
            deadline = t0 + 150

            while time.monotonic() < deadline:
                try:
                    msg = await asyncio.wait_for(ws.receive(), timeout=1.0)
                except asyncio.TimeoutError:
                    msg = None

                if msg is not None and msg.type == aiohttp.WSMsgType.TEXT:
                    d = json.loads(msg.data)
                    ev = d.get("event")
                    if ev == "playAudio":
                        chunk = base64.b64decode(d["media"]["payload"])
                        replies[turn] += 1
                        audio_bytes[turn] += len(chunk)
                        if replies[turn] == 1:
                            print(f"  [{time.monotonic()-t0:5.1f}s] first reply frame "
                                  f"for turn {turn + 1}")
                        last_audio = time.monotonic()
                    elif ev == "checkpoint":
                        # Answer it, which is what Plivo does once playback
                        # reaches the mark. The failing call never got this far.
                        await ws.send_str(json.dumps({
                            "event": "playedStream", "streamId": sid,
                            "name": d.get("name", ""),
                        }))
                        print(f"  [{time.monotonic()-t0:5.1f}s] checkpoint acked")
                    elif ev == "clearAudio":
                        print(f"  [{time.monotonic()-t0:5.1f}s] clearAudio")
                elif msg is not None and msg.type in (
                        aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.ERROR):
                    print(f"  [{time.monotonic()-t0:5.1f}s] socket closed by the server")
                    break

                # Turn one's reply has finished when the audio stops arriving.
                if (turn == 0 and replies[0] and last_audio
                        and time.monotonic() - last_audio > 2.0):
                    print(f"\n--- turn one reply done ({audio_bytes[0]/2/8000:.2f}s "
                          f"of audio), speaking turn two ---")
                    turn = 1
                    caller.say(two)
                    spoke_two_at = time.monotonic()
                    last_audio = None
                if turn == 1 and spoke_two_at and time.monotonic() - spoke_two_at > 60:
                    break

            caller.stop = True
            pump.cancel()

            print(f"\ninbound frames streamed: {caller.sent}")
            print(f"turn one reply: {replies[0]} frames, {audio_bytes[0]/2/8000:.2f}s")
            print(f"turn two reply: {replies[1]} frames, {audio_bytes[1]/2/8000:.2f}s")
            if replies[0] and replies[1]:
                print("\nRESULT: heard on both turns ✅")
            elif replies[0]:
                print("\nRESULT: the caller was NOT heard after the agent spoke ❌ "
                      "(reproduces the live failure)")
            else:
                print("\nRESULT: no reply at all, turn one already failed ❌")


asyncio.run(main())
