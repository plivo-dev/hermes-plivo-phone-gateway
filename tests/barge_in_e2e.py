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
QUESTION = "Tell me in detail about the history of the city of Paris."
BARGE = "Stop, stop, wait a moment."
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
    params = {"CallUUID": "harness-call", "From": "+919448678165", "To": "+912269123678"}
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
PHRASE = "What is two plus two? Please answer in one short sentence."

async def synth_pcm8k(text, gain=1.0):
    mp3 = b""
    async for ch in edge_tts.Communicate(text, "en-US-AriaNeural").stream():
        if ch["type"] == "audio":
            mp3 += ch["data"]
    p = subprocess.run(["ffmpeg","-hide_banner","-loglevel","error","-i","pipe:0",
                        "-f","s16le","-acodec","pcm_s16le","-ac","1","-ar","8000","pipe:1"],
                       input=mp3, capture_output=True)
    pcm = p.stdout
    if gain != 1.0:
        import audioop
        pcm = audioop.mul(pcm, 2, gain)
    return pcm

def mframe(seq, sid, pcm):
    return json.dumps({"event":"media","sequenceNumber":seq,"streamId":sid,
                       "media":{"track":"inbound","payload":base64.b64encode(pcm).decode()}})

async def main():
    q = await synth_pcm8k(QUESTION)
    barge = await synth_pcm8k(BARGE, gain=3.0)   # loud, to clear the barge threshold
    print(f"question {len(q)/2/8000:.1f}s | barge {len(barge)/2/8000:.1f}s (loud)")
    silence = b"\x00\x00"*160
    async with aiohttp.ClientSession() as s:
        ws_url = await fetch_stream_url(s)
        async with s.ws_connect(ws_url, protocols=["audio.drachtio.org"]) as ws:
            sid="harness-1"; seq=2
            await ws.send_str(json.dumps({"event":"start","sequenceNumber":1,
                "start":{"callId":"barge-call","streamId":sid,"tracks":["inbound"],
                         "mediaFormat":{"encoding":"audio/x-l16","sampleRate":8000}}}))
            for i in range(0,len(q),320):
                await ws.send_str(mframe(seq,sid,q[i:i+320])); seq+=1; await asyncio.sleep(0.02)
            for _ in range(40):
                await ws.send_str(mframe(seq,sid,silence)); seq+=1; await asyncio.sleep(0.02)
            print("question sent; waiting for the agent to start speaking...")

            got=0; before=0; after=0; cleared=False; barged=False; barge_at=None
            deadline=time.monotonic()+45
            async def inject_barge():
                nonlocal seq
                # send the loud barge audio as inbound frames (talking over agent)
                for i in range(0,len(barge),320):
                    await ws.send_str(mframe(seq,sid,barge[i:i+320])); seq+=1
                    await asyncio.sleep(0.02)
            while time.monotonic()<deadline:
                try:
                    msg=await asyncio.wait_for(ws.receive(), timeout=max(0.2,deadline-time.monotonic()))
                except asyncio.TimeoutError: break
                if msg.type==aiohttp.WSMsgType.TEXT:
                    d=json.loads(msg.data); ev=d.get("event")
                    if ev=="playAudio":
                        got+=1
                        if not barged: before+=1
                        else: after+=1
                        if got==1: print("  agent started speaking (first playAudio)")
                        # once the agent is clearly speaking, talk over it
                        if got==6 and not barged:
                            barged=True; barge_at=time.monotonic()
                            print("  >>> injecting barge-in speech (talking over the agent)")
                            asyncio.create_task(inject_barge())
                    elif ev=="clearAudio":
                        cleared=True
                        print(f"  >>> clearAudio received (playback flushed) at +{time.monotonic()-(barge_at or time.monotonic()):.2f}s after barge")
                elif msg.type in (aiohttp.WSMsgType.CLOSED,aiohttp.WSMsgType.CLOSING,aiohttp.WSMsgType.ERROR): break
                # stop early once we've seen the flush and a brief quiet window
                if cleared and barged and time.monotonic()-barge_at>3: break
            print(f"\nplayAudio before barge={before}, after barge={after}, clearAudio={cleared}")
            ok = barged and cleared
            print("BARGE-IN:", "SUCCESS — agent audio was flushed on barge-in ✅" if ok else "FAILED ❌")
asyncio.run(main())
