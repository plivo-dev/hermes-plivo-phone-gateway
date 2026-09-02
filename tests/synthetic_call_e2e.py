import os
import asyncio, base64, json, pathlib, subprocess, sys, time
import aiohttp, edge_tts, re
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from hermes_plivo_voice import utils as signature

PORT = os.environ.get("PLIVO_VOICE_WS_PORT", "8791")
LOCAL = f"127.0.0.1:{PORT}"
# The gateway is started with a placeholder public URL for these runs, so the
# Stream URL it returns has to be rewritten back to the local listener.
PUBLIC = os.environ.get("PLIVO_VOICE_PUBLIC_URL", "https://ws-audit.example.invalid")
PUBLIC_WS = PUBLIC.replace("https://", "wss://").replace("http://", "ws://")
ANSWER = f"http://{LOCAL}/plivo/voice/answer"
def _auth_token():
    """The adapter verifies with the scoped secret, i.e. ~/.hermes/.env."""
    import pathlib as _p
    for line in (_p.Path.home() / ".hermes/.env").read_text().splitlines():
        if line.startswith("PLIVO_AUTH_TOKEN="):
            return line.split("=", 1)[1].strip().strip('"').strip("'")
    return ""

AUTH_TOKEN = _auth_token()

async def fetch_stream_url(sess):
    """Do what Plivo does: POST a signed answer callback, read the Stream URL."""
    # The CallUUID here must equal the stream's callId, or the adapter cannot look
    # up the caller's number and the gateway sees the call id as the principal.
    params = {"CallUUID": f"harness-call-{RUN_ID}", "From": "+919448678165", "To": "+912269123678"}
    nonce = "harness-nonce-1"
    sig = signature.compute_v3_signature(
        # Plivo signs the public answer URL, which is what the server verifies
        # against, even though the request is delivered to the local listener.
        f"{PUBLIC}/plivo/voice/answer", params, nonce, AUTH_TOKEN)
    async with sess.post(ANSWER, data=params, headers={
            "X-Plivo-Signature-V3": sig, "X-Plivo-Signature-V3-Nonce": nonce}) as r:
        body = await r.text()
        print(f"  answer POST -> HTTP {r.status}")
        if r.status != 200:
            raise SystemExit(f"answer rejected: {body[:120]}")
    m = re.search(r">(wss?://[^<]+)<", body)
    url = m.group(1).replace(PUBLIC_WS, f"ws://{LOCAL}")
    print(f"  stream URL has token: {'?t=' in url}")
    return url

WS_URL = f"ws://{LOCAL}/plivo/voice/ws"

# Unique per run. A fixed call id put every run in one Hermes conversation, so a
# turn queued by an aborted run was answered during the next one, and that run
# reported no audio for a reply that was never about its own question.
RUN_ID = str(int(time.time()))
# One clause, no internal pause. The old phrase was "What is two plus two?
# Please answer in one short sentence.", and the endpointer correctly split it in
# two at the question mark. That was harmless while text-to-speech was
# whole-file, because the reply arrived long after the harness had finished
# sending. With a streaming provider the reply starts mid-phrase, the second
# sentence reads as the caller talking over the agent, and barge-in cancels the
# reply, so the run reported no audio while every component was working.
PHRASE = "What is two plus two"

async def synth_pcm8k(text):
    mp3 = b""
    async for ch in edge_tts.Communicate(text, "en-US-AriaNeural").stream():
        if ch["type"] == "audio":
            mp3 += ch["data"]
    p = subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-i","pipe:0",
                        "-f","s16le","-acodec","pcm_s16le","-ac","1","-ar","8000","pipe:1"],
                       input=mp3, capture_output=True)
    return p.stdout

def mframe(seq, sid, pcm):
    return json.dumps({"event":"media","sequenceNumber":seq,"streamId":sid,
                       "media":{"track":"inbound","payload":base64.b64encode(pcm).decode()}})

async def main():
    pcm = await synth_pcm8k(PHRASE)
    print(f"synth speech: {len(pcm)} bytes = {len(pcm)/2/8000:.2f}s @8k")
    silence = b"\x00\x00"*160
    async with aiohttp.ClientSession() as s:
        ws_url = await fetch_stream_url(s)
        async with s.ws_connect(ws_url, protocols=["audio.drachtio.org"]) as ws:
            sid = f"harness-stream-{RUN_ID}"
            await ws.send_str(json.dumps({"event":"start","sequenceNumber":1,
                "start":{"callId":f"harness-call-{RUN_ID}","streamId":sid,"tracks":["inbound"],
                         "mediaFormat":{"encoding":"audio/x-l16","sampleRate":8000}}}))
            seq=2
            for i in range(0,len(pcm),320):
                await ws.send_str(mframe(seq,sid,pcm[i:i+320])); seq+=1; await asyncio.sleep(0.02)
            for _ in range(70):
                await ws.send_str(mframe(seq,sid,silence)); seq+=1; await asyncio.sleep(0.02)
            print("sent question + trailing silence; listening for the agent's audio reply...")
            got=0; nbytes=0; reply=b""; deadline=time.monotonic()+30
            while time.monotonic()<deadline:
                try:
                    msg=await asyncio.wait_for(ws.receive(), timeout=max(0.2,deadline-time.monotonic()))
                except asyncio.TimeoutError: break
                if msg.type==aiohttp.WSMsgType.TEXT:
                    d=json.loads(msg.data); ev=d.get("event")
                    if ev=="playAudio":
                        chunk=base64.b64decode(d["media"]["payload"])
                        got+=1; nbytes+=len(chunk); reply+=chunk
                        if got==1: print("  >>> FIRST playAudio frame received — agent is speaking back!")
                    elif ev in ("checkpoint","clearAudio"): print("  event:",ev)
                elif msg.type in (aiohttp.WSMsgType.CLOSED,aiohttp.WSMsgType.CLOSING,aiohttp.WSMsgType.ERROR): break
            print(f"\nRESULT: playAudio frames={got}, reply audio={nbytes/2/8000:.2f}s")
            print("E2E:", "SUCCESS — agent replied with audio ✅" if got>0 else "NO AUDIO BACK ❌")
            if reply:
                import wave
                out=os.environ.get("PLIVO_VOICE_TEST_OUT", str(pathlib.Path(__file__).resolve().parent.parent / "demo" / "plivo_reply.wav"))
                with wave.open(out,"wb") as w:
                    w.setnchannels(1); w.setsampwidth(2); w.setframerate(8000); w.writeframes(reply)
                print("saved reply audio ->", out)
asyncio.run(main())
