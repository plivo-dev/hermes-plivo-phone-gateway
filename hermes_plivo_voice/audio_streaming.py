"""Plivo Audio Streaming WebSocket protocol: Answer XML + frame parse/build.

Verified against the Plivo Audio Streaming contract (JSON text frames):

Plivo -> server (acks playedStream / clearedAudio arrive on this side too):
  start  first frame; start.{callId,streamId,accountId,tracks,mediaFormat}
  media  media.payload (base64 raw audio), media.track, media.timestamp,
         media.chunk; top-level sequenceNumber, streamId
  dtmf   dtmf.digit
  stop

server -> Plivo:
  playAudio  media.{contentType, sampleRate, payload(base64)}
  checkpoint streamId, name   (acked with playedStream once actually played)
  clearAudio streamId         (acked with clearedAudio; use for barge-in)

This integration streams ``audio/x-l16;rate=8000`` (little-endian int16 PCM,
mono, 8 kHz), so a media payload decodes straight to PCM with no codec step.
This module is pure (parse/build only); the aiohttp socket loop lives with the
adapter.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Optional
from xml.sax.saxutils import escape, quoteattr

STREAM_CONTENT_TYPE = "audio/x-l16;rate=8000"  # for the <Stream> element
PLAYAUDIO_CONTENT_TYPE = "audio/x-l16"  # for outbound playAudio frames
SAMPLE_RATE = 8000


def answer_xml(ws_url: str, content_type: str = STREAM_CONTENT_TYPE) -> str:
    """Answer XML that opens a bidirectional L16-8k stream to ``ws_url``."""
    return (
        "<Response><Stream bidirectional=\"true\" "
        f"contentType={quoteattr(content_type)} keepCallAlive=\"true\">"
        f"{escape(ws_url)}</Stream></Response>"
    )


def hangup_xml(message: str = "") -> str:
    """Answer XML that ends the call, optionally speaking one line first.

    Used to turn away a caller who is not on the allowlist.
    """
    speak = f"<Speak>{escape(message)}</Speak>" if message else ""
    return f"<Response>{speak}<Hangup/></Response>"


@dataclass
class InboundFrame:
    event: str
    stream_id: Optional[str] = None
    pcm: Optional[bytes] = None  # decoded L16 PCM for a media frame
    dtmf: Optional[str] = None
    call_id: Optional[str] = None
    sequence: Optional[int] = None
    name: Optional[str] = None  # checkpoint mark on a playedStream ack


def parse_frame(raw: str) -> InboundFrame:
    """Parse one inbound JSON text frame into an ``InboundFrame``."""
    msg = json.loads(raw)
    event = msg.get("event", "")
    seq = msg.get("sequenceNumber")
    stream_id = msg.get("streamId")
    if event == "start":
        start = msg.get("start", {})
        return InboundFrame(
            event="start",
            stream_id=start.get("streamId") or stream_id,
            call_id=start.get("callId"),
            sequence=seq,
        )
    if event == "media":
        media = msg.get("media", {})
        payload = media.get("payload") or ""
        pcm = base64.b64decode(payload) if payload else b""
        return InboundFrame(event="media", stream_id=stream_id, pcm=pcm, sequence=seq)
    if event == "dtmf":
        return InboundFrame(event="dtmf", stream_id=stream_id, dtmf=msg.get("dtmf", {}).get("digit"))
    if event in ("playedStream", "clearedAudio"):
        return InboundFrame(
            event=event, stream_id=stream_id, sequence=seq,
            name=msg.get("name") or (msg.get(event) or {}).get("name") or "",
        )
    return InboundFrame(event=event or "unknown", stream_id=stream_id, sequence=seq)


def play_audio(pcm_l16_8k: bytes) -> str:
    """Build a playAudio frame carrying 8 kHz L16 PCM to the caller."""
    return json.dumps(
        {
            "event": "playAudio",
            "media": {
                "contentType": PLAYAUDIO_CONTENT_TYPE,
                "sampleRate": SAMPLE_RATE,
                "payload": base64.b64encode(pcm_l16_8k).decode("ascii"),
            },
        }
    )


def checkpoint(stream_id: str, name: str) -> str:
    """Mark a point in the outbound stream. Plivo acks ``playedStream`` once it
    has finished playing everything up to the mark, which is the only truthful
    signal that the caller actually heard the reply."""
    return json.dumps({"event": "checkpoint", "streamId": stream_id, "name": name})


def clear_audio(stream_id: str) -> str:
    """Build a clearAudio frame to flush queued playback (barge-in)."""
    return json.dumps({"event": "clearAudio", "streamId": stream_id})


