"""Plivo voice-channel adapter for Hermes: platform glue + server lifecycle.

This module owns the Hermes-facing surface only:
  - ``register()`` / ``BasePlatformAdapter`` lifecycle (connect/disconnect),
  - the aiohttp server hosting the answer webhook + media WebSocket routes,
  - autonomous configuration at connect (public URL + Plivo wiring, via
    :mod:`.setup`),
  - inbound dispatch (utterance → STT → ``MessageEvent`` → ``handle_message``),
  - outbound playback hooks: whole-file ``send_voice`` (Edge TTS et al.) and
    the five streaming-TTS sink methods (chunked-PCM providers).

The live per-call media loop, playback pacing, and barge-in live in
:mod:`.session`; VAD in the VAD layer in :mod:`.audio_utils`; the Plivo wire format in
:mod:`.audio_streaming`; resampling/normalization in :mod:`.audio_utils`.
"""

from __future__ import annotations

import asyncio

# Removed from the stdlib in 3.13; the audioop-lts dependency restores it
# under the same module name, so this import is correct on every version.
import audioop
import contextlib
import io
import logging
import os
import secrets
import shutil
import tempfile
import time
import wave
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import urlsplit

from gateway.config import Platform, PlatformConfig
from gateway.platforms.base import (
    AudioFormat,
    BasePlatformAdapter,
    MessageEvent,
    MessageType,
    SendResult,
    StreamingTTSHandle,
)

from . import audio_streaming, audio_utils, setup, utils

logger = logging.getLogger(__name__)

DEFAULT_STT_RATE = 16000
DEFAULT_WS_HOST = "0.0.0.0"
DEFAULT_WS_PORT = 8791
STT_NORMALIZE_PEAK = 9830  # target peak when lifting quiet telephony audio
SPEECH_PROBABILITY = 0.5  # Silero probability above which a frame is speech
BARGE_FRAMES = 4  # consecutive speech frames before the agent is interrupted
MIN_SPEECH_RATIO = 0.2  # least speech an utterance needs to be transcribed

# Per-turn context: the default persona writes for a screen, which reads long
# aloud.
DEFAULT_VOICE_PROMPT = (
    "You are talking to the caller on a live phone call, and your reply is read "
    "aloud by text-to-speech. Answer in one or two short spoken sentences. Take "
    "a third only when the answer would be wrong without it, and never take a "
    "fourth. When the full answer needs more than that, say the part that answers "
    "the question, then ask whether to carry on, so the caller decides instead of "
    "waiting through it. Do not "
    "list options or explain your reasoning, just answer, and offer the detail "
    "if they ask for it. Do not pad a short answer out to fill the space. Use plain "
    "conversational language with no "
    "markdown, lists, headings, code, or emoji. Reply with text only and never "
    "call a speech or text-to-speech tool, because the reply is spoken "
    "automatically. Audio produced by a tool arrives as an attachment after the "
    "call has ended, so the caller hears nothing. A call to an allowed number can "
    "be placed with the make_call tool. There is no tool here for transferring "
    "this call or for sending a message, and searching for one only spends the "
    "caller's time."
)
# A <think> block, because Hermes strips those on EVERY speech path through
# prepare_spoken_text, including voice-mode streaming. The previous marker,
# [[end_call]], was ours alone and nothing stripped it, so with streaming on the
# caller heard the agent say "end call" before the hangup. prepare_tts_text does
# strip it, but Hermes calls that only on the whole-file path.
#
# Detection still works because the reply content the adapter inspects is not
# passed through the speech cleaner. The strip at gateway/platforms/base.py:4105
# lives inside prepare_tts_text, a text-to-speech method, not the reply path.
END_CALL_MARKER = "<think>end_call</think>"
CLOSING_WHEN_AGENT_SAYS_NOTHING = "Goodbye."

DEFAULT_VOICE_PROMPT += (
    f" When the conversation is finished and the caller needs nothing further, end with "
    f"{END_CALL_MARKER} on its own after your closing sentence, and the call will be hung up."
)
VOICE_CHANNEL_PROMPT = os.getenv("PLIVO_VOICE_SYSTEM_PROMPT", DEFAULT_VOICE_PROMPT)

# The credentials without which the plugin cannot answer a call. Declared to the
# gateway, checked by is_connected, and prompted for by the manifest.
REQUIRED_ENV = ["PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_PHONE_NUMBER"]


# The name Hermes registers this platform under, and the exact key
# platform_toolsets is looked up by. A mismatch there is not an error, it
# silently means the platform is unrestricted, so the string lives once.
PLATFORM_NAME = "plivo_voice"

# Required on the media WebSocket so the socket cannot be driven by anyone who
# guesses the public URL. The TTL also allows a keepCallAlive reconnect.
STREAM_TOKEN_TTL_SECONDS = 300.0

# Longest we wait for Plivo to confirm a reply finished playing before giving up
# and acting anyway, so a lost ack cannot wedge a call open.
PLAYBACK_ACK_TIMEOUT = 20.0
# Added to the audio still owed to the caller, to cover network and Plivo jitter.
PLAYBACK_ACK_MARGIN_SECONDS = 2.0

# How long a lost media stream may stay unclaimed before the Plivo call is
# ended. Long enough for a keepCallAlive reconnect, short enough not to bill.
STREAM_LOST_GRACE_SECONDS = 10.0
# How often a live call reports what it is hearing. Long enough to stay out of
# the way, short enough that a caller who is not being heard leaves a trail.
MEDIA_HEARTBEAT_SECONDS = 10.0
# How long an outbound leg waits before speaking first. Someone who has just
# picked up often says "hello" themselves, and talking over that is worse than
# a moment of quiet, so the scripted opening yields to them.
OPENING_GRACE_SECONDS = 1.5
# Said when a call was placed with no stated purpose. A call that opens with
# nothing at all is the failure this exists to prevent.
OPENING_WITHOUT_A_PURPOSE = (
    "You placed this call and the person has just answered. Greet them briefly "
    "and ask how you can help."
)
# Quoted inside an instruction rather than dispatched as one. The opening takes
# the same path as transcribed speech, so a raw purpose reads as the callee
# talking and a question gets answered instead of asked.
OPENING_WITH_A_PURPOSE = (
    "You placed this call and the person has just answered. They have not said "
    "anything yet and cannot see any of this text. Greet them briefly, then in "
    "your own spoken words raise the following with them. It is your reason for "
    "calling, not something they said and not a question addressed to you, so "
    "never answer it yourself. Your reason for calling is: {purpose}"
)
# Simultaneous calls each hold a socket, an endpointer and a share of the
# machine doing speech-to-text. High enough that a real deployment never meets
# it, and present so a runaway cannot exhaust the host.
DEFAULT_MAX_CONCURRENT_CALLS = 20
AT_CAPACITY_MESSAGE = (
    "All lines are busy at the moment. Please call back shortly."
)


def allowed_callers_setting() -> str:
    """The configured inbound allowlist, read under the name Hermes declares."""
    return utils.env(setup.ALLOWED_USERS_ENV)


def allowed_destinations_setting() -> str:
    """The configured outbound allowlist, which the inbound one does not imply."""
    return utils.env(setup.ALLOWED_DESTINATIONS_ENV)


def _parse_numbers(raw: str) -> set:
    """Split a comma-separated allowlist, discarding blanks."""
    return {n.strip() for n in raw.split(",") if n.strip()}


def _pcm16_to_wav_bytes(pcm: bytes, sample_rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
    return buf.getvalue()


# --- per-call state and the live media loop ---

FRAME_BYTES_8K = 3200  # ~0.2 s of 8 kHz L16 per playAudio frame
FRAME_SECS = FRAME_BYTES_8K / 2 / audio_utils.PLIVO_SAMPLE_RATE


class PlaybackFailed(RuntimeError):
    """A playAudio frame could not be handed to Plivo, so a reply was cut short.

    Distinct from barge-in, where the caller chose to stop the reply, and from a
    reply that finished: this one means part of the answer was never heard and
    nothing downstream may treat the turn as delivered.
    """


@dataclass
class SessionSettings:
    """Tunables shared by every call (built once by the adapter from env)."""

    stt_rate: int = 16000
    barge_frames_needed: int = 4  # consecutive hot frames before interrupting
    min_speech_ratio: float = 0.2  # skip an utterance that was mostly not speech
    stt_norm_peak: int = 9830  # level the transcriber and the barge-in check share
    speech_probability: float = 0.5  # Silero probability above which a frame is speech
    raw_dump_path: str = ""  # if set, append raw 8k L16 for offline analysis
    idle_timeout: float = 60.0  # end the call after this much silence; 0 disables
    max_call_seconds: float = 600.0  # hard cap on call length; 0 disables


@dataclass
class PlaybackTracker:
    """How much of this turn's audio Plivo has been given but cannot have played.

    Both send paths hand audio over ahead of real time, the paced one by a fixed
    lead and the streaming one by however fast the provider produces it, so "the
    send loop returned" is not "the caller heard it". Plivo acks a checkpoint
    with ``playedStream`` once it really has played up to a mark, and this holds
    the state that turns those two facts into a bounded wait.
    """

    secs_sent: float = 0.0
    epoch: float = 0.0  # monotonic, when this turn's audio started going out
    mark: str = ""
    _acked: Any = None  # asyncio.Event, set when Plivo acks the mark

    def note_sent(self, pcm8k_bytes: int) -> None:
        """Record 8 kHz mono audio handed to Plivo during the current turn."""
        if not self.epoch:
            self.epoch = time.monotonic()
        self.secs_sent += pcm8k_bytes / 2 / audio_utils.PLIVO_SAMPLE_RATE

    def owed(self) -> float:
        """Seconds handed over that cannot have played yet."""
        if not self.epoch:
            return 0.0
        return max(0.0, self.secs_sent - (time.monotonic() - self.epoch))

    def budget(self, timeout: float) -> float:
        """The longest worth waiting for an ack.

        Waiting the full timeout when a second of audio is outstanding is dead
        air on the line, so cap it by what the caller is still owed.
        """
        return min(timeout, self.owed() + PLAYBACK_ACK_MARGIN_SECONDS)

    def reset(self) -> None:
        self.secs_sent = 0.0
        self.epoch = 0.0

    def new_mark(self) -> str:
        """Arm the tracker for a fresh checkpoint and return its name."""
        self._acked = asyncio.Event()
        self.mark = f"turn-{int(time.monotonic() * 1000)}"
        return self.mark

    def note_acked(self, name: str) -> None:
        """Plivo confirmed playback up to a mark."""
        if self._acked is not None and (not name or name == self.mark):
            self._acked.set()

    async def wait_acked(self, budget: float) -> None:
        await asyncio.wait_for(self._acked.wait(), timeout=budget)


@dataclass
class CallSession:
    """State and behavior for one live call, keyed by chat_id."""

    chat_id: str
    ws: Any  # aiohttp.web.WebSocketResponse
    stream_id: Optional[str] = None
    in_resampler: Any = None  # 8k -> STT rate
    endpointer: Any = None
    out_resampler: Any = None  # Hermes TTS rate -> 8k (streaming path, per turn)
    streaming: bool = False
    handle: Any = None  # StreamingTTSHandle while the streaming sink is active
    speaking: bool = False  # True while a whole-file reply is playing out
    interrupt: bool = False  # set by barge-in to stop the paced playback
    barge_frames: int = 0  # consecutive speech frames during playback (debounce)
    caller_number: Optional[str] = None  # from the answer webhook, not the stream
    started_at: float = 0.0  # monotonic, set when the stream opens
    last_activity: float = 0.0  # monotonic, last caller speech or keypad press
    caller_spoke_at: float = 0.0  # monotonic, caller speech only, never a reply
    end_after_reply: bool = False  # the agent asked to finish the call
    raw_dump: Any = None  # open file handle when PLIVO_VOICE_RAW_DUMP is set
    last_reply_interrupted: bool = False  # the caller talked over the last reply
    saw_stop: bool = False  # Plivo sent a stop frame, so the call really ended
    audio_started: bool = False  # a frame of this reply has actually gone out
    playback: PlaybackTracker = field(default_factory=PlaybackTracker)
    tasks: set = field(default_factory=set)
    ws_lock: Any = field(default_factory=asyncio.Lock)
    turn_lock: Any = field(default_factory=asyncio.Lock)

    async def ws_send(self, data: str) -> None:
        """Serialized WebSocket write (aiohttp allows only one writer)."""
        async with self.ws_lock:
            await self.ws.send_str(data)

    def spawn(self, coro) -> None:
        """Run a per-call task, tracked so teardown can cancel it."""
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self._task_finished)

    def _task_finished(self, task) -> None:
        """Forget the task, and never let it fail in silence.

        Nothing awaits these, so an exception in one is discarded along with
        whatever the task was responsible for. The watchdog dying quietly would
        take both call limits with it.
        """
        self.tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            logger.error(
                "[plivo_voice] a task for call %s failed: %s",
                self.chat_id, exc, exc_info=exc,
            )

    def begin_turn(self) -> None:
        """Clear the per-turn state before a reply starts going out.

        Barge-in state and the end-of-call request both belong to one turn, so a
        reply must never inherit either from the turn before it.
        """
        self.barge_frames = 0
        self.interrupt = False
        self.end_after_reply = False
        self.audio_started = False
        self.playback.reset()

    def cancel_tasks(self) -> None:
        for t in list(self.tasks):
            t.cancel()

    async def play_pcm8k(self, pcm8k: bytes) -> tuple[int, bool]:
        """Play a whole reply (8 kHz L16 PCM) as paced ``playAudio`` frames.

        Paced slightly ahead of real time so barge-in can stop mid-reply;
        sending everything at once would fill Plivo's buffer and leave nothing
        to interrupt. Returns (frames sent, interrupted) and raises
        :class:`PlaybackFailed` when a frame could not be sent.
        """
        frames = 0
        self.playback.note_sent(len(pcm8k))
        for i in range(0, len(pcm8k), FRAME_BYTES_8K):
            if self.interrupt:
                logger.info("[plivo_voice] playback interrupted by caller after %d frames", frames)
                return frames, True
            try:
                await self.ws_send(audio_streaming.play_audio(pcm8k[i : i + FRAME_BYTES_8K]))
            except Exception as exc:
                raise PlaybackFailed(f"playAudio failed after {frames} frames: {exc}") from exc
            # Set once a frame is actually out, not before. A reply interrupted
            # at frame zero has not started, and the barge-in guard reads this.
            self.audio_started = True
            frames += 1
            await asyncio.sleep(FRAME_SECS * 0.8)  # keep ~20% lead buffer
        return frames, False

    def caller_speaking_since(self, mark: float) -> bool:
        """Whether the caller has spoken since ``mark``, or is speaking now.

        The endpointer is optional, so this never reaches into it blindly. A
        session without one has no speech detection and cannot report speech.
        """
        if self.endpointer is not None and self.endpointer.in_speech:
            return True
        return self.caller_spoke_at >= mark

    async def await_playback(self, timeout: float) -> bool:
        """Send a checkpoint and wait for Plivo to confirm playback finished.

        Frames are paced ahead of real time, so the send loop returning means
        the audio has been handed over, not heard. Plivo acks ``playedStream``
        once it has actually played up to the mark, which is what anything
        happening "after the reply" has to wait for.
        """
        if not self.stream_id:
            return False
        mark = self.playback.new_mark()
        try:
            await self.ws_send(audio_streaming.checkpoint(self.stream_id, mark))
        except Exception:
            return False
        waited = time.monotonic()
        budget = self.playback.budget(timeout)
        try:
            await self.playback.wait_acked(budget)
            logger.info(
                "[plivo_voice] playback confirmed by Plivo after %.1fs", time.monotonic() - waited
            )
            return True
        except (asyncio.TimeoutError, TimeoutError):
            # Plivo is documented to ack a checkpoint with playedStream. If it
            # does not, everything gated on the ack pays this timeout, so say so
            # loudly rather than degrading quietly.
            logger.warning(
                "[plivo_voice] Plivo did not acknowledge playback within %.1fs, so the reply "
                "may have been cut short. If this repeats, checkpoint acks are not arriving.",
                budget,
            )
            return False

    async def barge_in(self) -> None:
        """Stop the agent's audio the moment the caller talks over it.

        ``interrupt`` stops the paced whole-file playback loop and
        ``handle.aborted`` stops the streaming-TTS sink; ``clearAudio`` flushes
        whatever Plivo has already buffered so the caller hears silence at
        once. No generation-time interrupt is needed: on the whole-file path
        the agent's turn completed before playback, and the caller's follow-on
        speech dispatches a new turn, which the gateway uses to interrupt any
        turn still in flight.
        """
        self.interrupt = True
        self.speaking = False
        self.streaming = False
        if self.handle is not None:
            self.handle.aborted = True
        if self.stream_id:
            # Best effort: the socket may already be gone with the call.
            with contextlib.suppress(Exception):
                await self.ws_send(audio_streaming.clear_audio(self.stream_id))


async def decode_to_pcm8k(audio_path: str) -> bytes:
    """Decode any audio file (e.g. the TTS MP3) to 8 kHz mono s16le via ffmpeg."""
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(FFMPEG_HINT)
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-nostdin", "-loglevel", "error", "-i", audio_path,
        "-f", "s16le", "-acodec", "pcm_s16le", "-ac", "1", "-ar", "8000", "pipe:1",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await proc.communicate()
    finally:
        # A barge-in cancels the task awaiting communicate(), and cancellation
        # alone leaves the child running with a pipe nobody reads.
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                proc.kill()
            with contextlib.suppress(Exception):
                await asyncio.shield(proc.wait())
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed: {err.decode(errors='replace')[:200]}")
    return out


def should_reap_stream(call: "CallSession") -> bool:
    """Whether losing this stream should end the Plivo call.

    A ``stop`` frame means the caller hung up and the leg is already gone.
    Anything else, a dropped socket or a vanished tunnel, leaves the call up
    because the answer document asked Plivo to keep it alive.
    """
    return not call.saw_stop


async def run_media_ws(
    request,
    *,
    settings: SessionSettings,
    calls: Dict[str, CallSession],
    endpointer_factory: Callable[[], Any],
    on_utterance: Callable[[CallSession, bytes], Awaitable[None]],
    on_dtmf: Optional[Callable[[CallSession, str], Awaitable[None]]] = None,
    caller_for: Optional[Callable[[str], Optional[str]]] = None,
    on_call_start: Optional[Callable[[CallSession], None]] = None,
    on_call_end: Optional[Callable[[str], None]] = None,
    on_stream_lost: Optional[Callable[[str], None]] = None,
):
    """Serve one Plivo media WebSocket connection (one call), start to finish.

    Plivo negotiates the ``audio.drachtio.org`` subprotocol; the handshake
    fails unless the server offers it.
    """
    from aiohttp import web

    # heartbeat: ping every 30s so a silently dead transport (e.g. a vanished
    # tunnel) is detected and reaped instead of lingering as a zombie session.
    ws = web.WebSocketResponse(protocols=("audio.drachtio.org",), heartbeat=30.0)
    await ws.prepare(request)
    logger.info("[plivo_voice] media WS connected (negotiated subprotocol=%s)", ws.ws_protocol)
    call: Optional[CallSession] = None
    media_count = 0
    rms_max = 0  # a near-zero peak means the caller's audio never arrived
    # Per-window counters for the heartbeat below. rms_max alone covers the whole
    # call, so it cannot say whether the audio arriving right now carries speech,
    # which is the question when a caller reports not being heard.
    beat_at = time.monotonic()
    beat_frames = 0
    beat_rms_sum = 0
    beat_rms_max = 0
    beat_prob_max = 0.0
    beat_hot = 0
    beat_barge_max = 0
    try:
        async for msg in ws:
            if msg.type != web.WSMsgType.TEXT:
                logger.debug("[plivo_voice] non-text ws frame: %s", msg.type)
                continue
            try:
                frame = audio_streaming.parse_frame(msg.data)
            except Exception as exc:
                logger.debug("[plivo_voice] bad frame: %s", exc)
                continue

            if frame.event == "start":
                if call is not None:
                    # Replacing the session here would strand the previous one's
                    # dump handle and tasks, which only this frame's teardown
                    # closes.
                    logger.warning(
                        "[plivo_voice] ignoring a second start frame on the socket "
                        "already serving %s", call.chat_id,
                    )
                    continue
                chat_id = frame.call_id or frame.stream_id or "unknown-call"
                call = CallSession(
                    chat_id=chat_id,
                    ws=ws,
                    stream_id=frame.stream_id,
                    in_resampler=audio_utils.Resampler(audio_utils.PLIVO_SAMPLE_RATE, settings.stt_rate),
                    endpointer=endpointer_factory(),
                )
                # The caller's number arrives on the answer webhook, not in the
                # stream, so the adapter looks it up by call id.
                if caller_for is not None:
                    call.caller_number = caller_for(chat_id)
                call.started_at = call.last_activity = time.monotonic()
                calls[chat_id] = call
                if on_call_start is not None:
                    on_call_start(call)
                if settings.raw_dump_path:
                    # One handle per call, closed in this function's finally, so a
                    # context manager cannot express its lifetime. Unbuffered so a
                    # crashed call still leaves a complete dump.
                    try:
                        call.raw_dump = open(  # noqa: ASYNC230, SIM115
                            settings.raw_dump_path, "ab", buffering=0
                        )
                    except OSError as exc:
                        logger.warning("[plivo_voice] raw dump unavailable: %s", exc)
                logger.info(
                    "[plivo_voice] call started chat_id=%s stream=%s vad=%s",
                    chat_id, frame.stream_id,
                    "silero",
                )

            elif frame.event == "media" and call is not None and frame.pcm:
                media_count += 1
                if call.raw_dump is not None:
                    call.raw_dump.write(frame.pcm)
                pcm_stt = call.in_resampler.convert(frame.pcm)
                if not pcm_stt:
                    continue
                rms = audioop.rms(pcm_stt, 2)
                rms_max = max(rms_max, rms)
                beat_frames += 1
                beat_rms_sum += rms
                beat_rms_max = max(beat_rms_max, rms)
                _prob = float(getattr(call.endpointer, "last_prob", -1.0) or 0.0)
                beat_prob_max = max(beat_prob_max, _prob)
                if _prob >= settings.speech_probability:
                    beat_hot += 1
                beat_barge_max = max(beat_barge_max, call.barge_frames)
                now = time.monotonic()
                if now - beat_at >= MEDIA_HEARTBEAT_SECONDS:
                    # One line per window, so a call that goes quiet leaves
                    # evidence of why rather than an absence of log lines. A
                    # caller who was audible for one turn and inaudible for the
                    # next produced no diagnostic at all before this.
                    # Peaks and counts, not the last frame. The final frame of a
                    # ten-second window is almost always silence, so reporting its
                    # probability said nothing about whether the caller was heard.
                    # barge_run is the longest consecutive speech streak reached,
                    # which is what the interrupt threshold actually tests.
                    logger.info(
                        "[plivo_voice] listening on %s: %d frames, rms mean %d max %d, speech "
                        "probability max %.2f, %d frames over %.2f, barge_run %d/%d, "
                        "in_speech=%s, reply_in_flight=%s",
                        call.chat_id, beat_frames, beat_rms_sum // max(beat_frames, 1),
                        beat_rms_max, beat_prob_max, beat_hot, settings.speech_probability,
                        beat_barge_max, settings.barge_frames_needed,
                        call.endpointer.in_speech, call.speaking or call.streaming,
                    )
                    beat_at, beat_frames, beat_rms_sum = now, 0, 0
                    beat_rms_max = beat_prob_max = beat_hot = beat_barge_max = 0
                # Audio has to be *playing* before the caller counts as talking
                # over it. A reply in flight with nothing played yet used to
                # divert the caller's speech to barge-in detection and then drop
                # it, which left the call deaf for as long as the turn took.
                #
                # The whole-file path sets ``speaking`` when playback starts. The
                # streaming sink opens at the start of the turn, so without
                # audio_started a stalled model leaves the caller unheard.
                if (call.speaking or call.streaming) and call.audio_started:
                    # Lifted to the same level the transcriber gets. A quiet line
                    # left this check reading the raw frame while speech-to-text
                    # read a normalised utterance, so Silero returned about 0.00
                    # on audio it transcribed correctly and barge-in never fired.
                    if call.endpointer.is_speech(
                        audio_utils.normalize_peak(pcm_stt, settings.stt_norm_peak)
                    ):
                        call.barge_frames += 1
                        if call.barge_frames >= settings.barge_frames_needed:
                            logger.info("[plivo_voice] barge-in detected (caller spoke over agent)")
                            await call.barge_in()
                            call.barge_frames = 0
                    else:
                        call.barge_frames = 0
                else:
                    # Nothing is playing, so nothing can be talked over.
                    call.barge_frames = 0
                    utterance = call.endpointer.feed(pcm_stt)
                    # Mid-turn speech counts, or the idle watchdog ends an
                    # active conversation. Recorded separately from
                    # last_activity, which a finished reply also bumps, so
                    # end-of-call can ask about the caller alone.
                    if utterance or call.endpointer.in_speech:
                        call.last_activity = call.caller_spoke_at = time.monotonic()
                    if utterance:
                        logger.info(
                            "[plivo_voice] utterance endpointed: %d bytes at frame %d",
                            len(utterance), media_count,
                        )
                        call.spawn(on_utterance(call, utterance))

            elif frame.event == "dtmf" and call is not None and frame.dtmf:
                # Keypad presses are this channel's equivalent of the slash
                # commands the chat platforms expose.
                if on_dtmf is not None:
                    call.spawn(on_dtmf(call, frame.dtmf))
                else:
                    logger.debug("[plivo_voice] dtmf %s (no handler)", frame.dtmf)

            elif frame.event == "media" and call is None:
                logger.debug("[plivo_voice] media frame before start; ignoring")

            elif frame.event == "playedStream" and call is not None:
                call.playback.note_acked(frame.name or "")

            elif frame.event == "clearedAudio":
                logger.debug("[plivo_voice] Plivo confirmed the playback buffer was flushed")

            elif frame.event == "stop":
                if call is not None:
                    call.saw_stop = True
                logger.info("[plivo_voice] stop frame after %d media frames", media_count)
                break
    except Exception:
        logger.exception("[plivo_voice] media WS handler crashed")
    finally:
        if call is not None:
            # With keepCallAlive Plivo may reconnect the same call on a new
            # socket, whose start frame overwrites the registry entry. Every
            # effect that reaches outside this socket has to be skipped then,
            # not just the eviction, or a stale teardown reaches into the live
            # session.
            if calls.get(call.chat_id) is call:
                calls.pop(call.chat_id, None)
                # Do not retain the caller's number past the call.
                if on_call_end is not None:
                    on_call_end(call.chat_id)
                # keepCallAlive keeps the Plivo leg up when the socket dies
                # without a stop frame, so nothing would end the call until the
                # length cap.
                if on_stream_lost is not None and should_reap_stream(call):
                    on_stream_lost(call.chat_id)
            else:
                logger.info(
                    "[plivo_voice] a newer socket owns call %s, so this teardown "
                    "only releases its own resources", call.chat_id,
                )
            # Cancel in-flight per-call tasks (STT, agent turn, playback) so
            # they do not keep running against a call that has ended.
            call.cancel_tasks()
            if call.raw_dump is not None:
                with contextlib.suppress(OSError):
                    call.raw_dump.close()
                call.raw_dump = None
            logger.info(
                "[plivo_voice] call ended chat_id=%s (media frames=%d, rms_max=%d)",
                call.chat_id, media_count, rms_max,
            )
    return ws


class PlivoVoiceAdapter(BasePlatformAdapter):
    """Bridges a Plivo Audio Streaming call to Hermes' STT / agent / TTS."""

    def __init__(self, config: PlatformConfig):
        platform = Platform("plivo_voice")
        super().__init__(config=config, platform=platform)
        self._host = DEFAULT_WS_HOST
        self._port = int(utils.env("PLIVO_VOICE_WS_PORT", str(DEFAULT_WS_PORT)))
        # Fixed rather than configurable; see the README on why.
        self._stt_rate = DEFAULT_STT_RATE
        self._stt_norm_peak = STT_NORMALIZE_PEAK
        self._vad_prob = SPEECH_PROBABILITY
        self._settings = SessionSettings(
            stt_rate=self._stt_rate,
            barge_frames_needed=BARGE_FRAMES,
            stt_norm_peak=self._stt_norm_peak,
            speech_probability=self._vad_prob,
            raw_dump_path=utils.env("PLIVO_VOICE_RAW_DUMP"),
            min_speech_ratio=MIN_SPEECH_RATIO,
            idle_timeout=float(utils.env("PLIVO_VOICE_IDLE_TIMEOUT", "60")),
            max_call_seconds=float(utils.env("PLIVO_VOICE_MAX_CALL_SECONDS", "600")),
        )
        # Inbound authenticity. Plivo signs its callbacks; verification is on by
        # default and can be waived for local experiments.
        self._insecure_no_signature = utils.env("PLIVO_VOICE_INSECURE_NO_SIGNATURE").lower() in ("true", "1", "yes")
        self._streaming_tts_enabled = utils.env("PLIVO_VOICE_STREAMING_TTS").lower() in ("true", "1", "yes")
        self._max_concurrent = int(
            utils.env("PLIVO_VOICE_MAX_CONCURRENT_CALLS", str(DEFAULT_MAX_CONCURRENT_CALLS))
        )
        # Convenience filter only; caller ID is spoofable and the signature check
        # is the real gate.
        self._allowed_callers = _parse_numbers(allowed_callers_setting())
        # Independent of the inbound list, and deliberately asymmetric on empty.
        # Empty inbound leaves the decision to the gateway's own settings, which
        # refuse a caller nobody listed. Empty outbound refuses every call.
        self._allowed_destinations = _parse_numbers(allowed_destinations_setting())
        # token -> (monotonic expiry, whether a stream has claimed it)
        self._stream_tokens: Dict[str, tuple] = {}
        # call uuid -> (caller number, monotonic time it was recorded)
        self._callers: Dict[str, tuple] = {}
        # Openings owed to outbound legs, keyed by call uuid until the
        # media stream for that call starts.
        self._openings: Dict[str, str] = {}
        # call uuid -> monotonic time its first answer callback was served.
        # keepCallAlive means one leg can be answered more than once, and only
        # the first answer opens the conversation.
        self._answered: Dict[str, float] = {}
        self._public_base: Optional[str] = None  # https base, resolved at connect
        self._tunnel: Optional[Any] = None  # TunnelSupervisor when one was spawned
        self._warmup_task: Optional[Any] = None  # speech-recognition preload
        self._tts_warmup_task: Optional[Any] = None  # text-to-speech preload
        self._reap_tasks: set = set()  # pending "stream lost" reaps
        self._runner = None
        self._calls: Dict[str, CallSession] = {}

    # --- lifecycle ---

    async def connect(self, *, is_reconnect: bool = False) -> bool:
        from aiohttp import web

        logger.info("[plivo_voice] connect() starting (reconnect=%s)", is_reconnect)
        setup.check_tts_latency(streaming_enabled=self._streaming_tts_enabled)
        setup.check_reachable_tools(PLATFORM_NAME)

        if self._runner is None:
            app = web.Application()
            app.router.add_post(setup.ANSWER_PATH, self._handle_answer)
            app.router.add_get(setup.WS_PATH, self._handle_media_ws)
            # Reachable through the public tunnel, so it reveals nothing but liveness.
            async def _health(_):
                return web.Response(text="ok")

            app.router.add_get(setup.HEALTH_PATH, _health)
            self._runner = web.AppRunner(app)
            await self._runner.setup()
            site = web.TCPSite(self._runner, self._host, self._port)
            try:
                await site.start()
            except OSError as exc:
                await self._runner.cleanup()
                self._runner = None
                msg = (
                    f"[plivo_voice] port {self._port} is not available ({exc}). Another Hermes "
                    f"gateway is most likely already running, in which case stop it with "
                    f"'hermes gateway stop'. To run two side by side, set PLIVO_VOICE_WS_PORT "
                    f"to a free port."
                )
                logger.error(msg)
                self._set_fatal_error("plivo_voice_port_unavailable", msg, retryable=False)
                return False
            logger.info("[plivo_voice] serving on %s:%d", self._host, self._port)

        # Autonomous configuration. Only the configured base is resolved here,
        # because everything else it can involve, fetching cloudflared, opening a
        # tunnel, DNS propagation and the Plivo writes, outlasts the 30 seconds
        # the gateway allows connect().
        configured = setup.configured_public_base()
        # Keep serving on the base already resolved until the new one is ready.
        # Clearing it here left signature verification building a host-less URL
        # for the whole of tunnel setup, which rejects every callback that
        # arrives in that window.
        if configured or not self._public_base:
            self._public_base = configured
        self._wire_task = asyncio.create_task(self._provision(configured))
        self._warmup_task = asyncio.create_task(self._warm_up_recognition())
        self._tts_warmup_task = asyncio.create_task(self._warm_up_speech())

        if self._insecure_no_signature:
            logger.warning(
                "[plivo_voice] PLIVO_VOICE_INSECURE_NO_SIGNATURE is set, so callback "
                "signatures are not verified and anyone who reaches %s can place this "
                "agent on a call. Unset it outside local development.",
                self._public_base or f"port {self._port}",
            )
        self._report_allowlists()
        self._running = True
        logger.info(
            "[plivo_voice] listening on %s:%d. Resolving the public URL and configuring the "
            "Plivo side now; the number is not callable until that finishes.",
            self._host, self._port,
        )
        return True

    async def _provision(self, configured: Optional[str]) -> None:
        """Resolve the public URL and wire Plivo, off connect()'s 30s budget.

        Takes the configured base rather than reading the one already resolved,
        so a reconnect after a tunnel died opens a new one instead of wiring
        Plivo to the address that just went away.
        """
        base, tunnel = configured, None
        if not base:
            base, tunnel = await setup.resolve_public_base(self._port)
        if not base:
            msg = (
                "[plivo_voice] no public URL: set PLIVO_VOICE_PUBLIC_URL "
                "(public host / named tunnel) or install cloudflared"
            )
            logger.error(msg)
            self._set_fatal_error("plivo_voice_no_public_url", msg, retryable=True)
            return
        self._public_base = base
        self._tunnel = tunnel
        if tunnel is not None:
            # A dev tunnel can die and come back on a new URL; re-wire Plivo then.
            tunnel.on_new_url = self._on_new_public_url
        logger.info("[plivo_voice] serving the answer webhook at %s%s", base, setup.ANSWER_PATH)
        await self._finish_wiring(base, spawned=tunnel is not None)

    async def _warm_up_speech(self) -> None:
        """Open the text-to-speech provider's connection before a caller needs it.

        The first synthesis of a process pays TLS, DNS and client construction on
        top of the audio itself. Measured against OpenAI here, that is 3.99s to
        first audio cold against 1.24s warm, and the caller hears every bit of it
        as dead air on the first reply.

        Synthesising a couple of characters and discarding the audio moves that
        cost to startup, where nobody is waiting. It reads the same configuration
        the reply path reads and changes nothing about how a reply is produced.
        """
        try:
            label, sent = await asyncio.get_running_loop().run_in_executor(
                None, lambda: setup.synthesize_sample(streaming=self._streaming_tts_enabled),
            )
            logger.info(
                "[plivo_voice] text-to-speech is warm (%s, %d bytes discarded)", label, sent,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Not fatal, since the provider may recover before anyone calls. Loud,
            # because a provider that stays broken answers every caller with
            # silence and leaves no other trace.
            logger.warning(
                "[plivo_voice] text-to-speech produced no audio, so callers will hear "
                "silence until it works: %s", exc,
            )

    async def _warm_up_recognition(self) -> None:
        """Load the speech-to-text model before the first caller needs it.

        Hermes builds its local model lazily on first use and the default
        download is around 140 MB, so on a fresh install the first caller waits
        through the download and the model load with no audio. On a slow link
        that can outlast this plugin's own idle timeout and end the call before
        a reply exists. Warming it here moves that cost to startup, where
        nobody is listening.
        """
        try:
            pcm = b"\x00\x00" * (self._stt_rate // 10)  # 100 ms of silence
            await asyncio.get_running_loop().run_in_executor(None, self._transcribe, pcm)
            logger.info("[plivo_voice] speech-to-text is warm")
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A cold model just means the first call pays the cost, so this is
            # never fatal.
            logger.debug("[plivo_voice] speech-to-text warm-up skipped: %s", exc)

    async def _wire_when_reachable(self, base: str, *, attempts: int) -> None:
        """Provision the Plivo side once the public URL is known to serve.

        Shared by first startup and by a dev tunnel that moved, so the two
        cannot drift. The tunnel-moved path used to call the wait and throw the
        answer away, which is the same discarded-return-value bug that once let
        READY be printed for a hostname answering NXDOMAIN.

        Reachability is settled before provisioning because Plivo validates the
        answer URL's domain when it is written.
        """
        verdict = await setup.wait_for_public_url(base, attempts=attempts)
        if verdict == setup.REACH_UNREACHABLE:
            logger.error(
                "[plivo_voice] %s resolves but never answered at %s, so the tunnel is not "
                "serving and calls will not arrive. Restart to take a fresh tunnel, or set "
                "PLIVO_VOICE_PUBLIC_URL to a stable host.",
                urlsplit(base).hostname or base, base,
            )
            self._set_fatal_error(
                "plivo_voice_unreachable", "public URL not reachable", retryable=True
            )
            return

        wired = await setup.auto_wire(base)
        number = utils.env("PLIVO_PHONE_NUMBER")
        if wired and number and verdict == setup.REACH_VERIFIED:
            # READY is the only signal an operator has that the number works, so
            # it is claimed once and only after a request has completed from
            # outside. A resolving hostname and a live tunnel process are both
            # weaker facts, and both have been true here while callers could not
            # reach us.
            logger.info("[plivo_voice] READY. Call %s to talk to the agent.", number)
        elif wired and number:
            # Wired but unproven. The local resolver could not answer for the
            # hostname, which is a fault on this machine rather than in the
            # tunnel or the plugin, so the number is left working and the promise
            # is withheld instead.
            logger.warning(
                "[plivo_voice] %s is wired to %s, but the round trip could not be checked "
                "from this host because %s does not resolve through the local resolver. "
                "Plivo resolves the hostname with its own resolvers, so calls can still "
                "arrive.",
                number, base, urlsplit(base).hostname or base,
            )
        elif setup.auto_wire_enabled():
            # Only a warning when provisioning was meant to happen. An operator
            # who turned it off already knows.
            logger.warning(
                "[plivo_voice] the Plivo side is not configured, so calls will not reach "
                "the agent yet. The messages above say why. The answer webhook to point a "
                "Plivo application at is %s%s",
                base, setup.ANSWER_PATH,
            )

    async def _finish_wiring(self, base: str, *, spawned: bool) -> None:
        """Finish provisioning, then say plainly that the agent can be called.

        Detached from ``connect()``, so this closing log line is the only signal
        a person has that the number is live, which is why it is stated once and
        stated clearly.

        A spawned quick tunnel is given three minutes to come up, because a new
        hostname can take that long to propagate. An operator-supplied
        ``PLIVO_VOICE_PUBLIC_URL`` is given fifteen seconds, so a mistyped
        hostname is reported almost at once rather than after a long silence.
        """
        try:
            await self._wire_when_reachable(base, attempts=60 if spawned else 5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - network failures
            logger.error("[plivo_voice] background wiring failed: %s", exc)

    async def _on_new_public_url(self, url: str) -> None:
        """Re-provision after the dev tunnel came back on a different URL."""
        logger.info("[plivo_voice] public URL changed to %s, re-wiring Plivo", url)
        self._public_base = url
        try:
            await self._wire_when_reachable(url, attempts=60)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - network failures
            logger.error("[plivo_voice] re-wiring after the tunnel moved failed: %s", exc)

    async def disconnect(self) -> None:
        pending = []
        for name in ("_wire_task", "_warmup_task", "_tts_warmup_task"):
            task = getattr(self, name, None)
            if task is not None and not task.done():
                task.cancel()
                pending.append(task)
        for task in list(self._reap_tasks):
            task.cancel()
            pending.append(task)
        for call in list(self._calls.values()):
            pending.extend(t for t in call.tasks if not t.done())
            call.cancel_tasks()
            try:
                async with call.ws_lock:
                    await call.ws.close()
            except Exception:
                pass
        # Let the cancellations run to completion here. A task that is cancelled
        # and abandoned does its cleanup whenever the loop next reaches it, which
        # can be after the loop is gone, stranding an open HTTP session.
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._calls.clear()
        if self._tunnel is not None:
            with contextlib.suppress(Exception):
                await self._tunnel.stop()
            self._tunnel = None
        self._stream_tokens.clear()
        self._callers.clear()
        self._openings.clear()
        self._public_base = None
        if self._runner:
            await self._runner.cleanup()
            self._runner = None
        self._running = False
        logger.info("[plivo_voice] disconnected")

    @property
    def _public_ws_url(self) -> str:
        """The media WebSocket URL the answer document points Plivo at.

        Built by replacing whatever scheme the base carries rather than by
        rewriting a literal one, so it can never hand Plivo a URL that is not a
        WebSocket URL.
        """
        base = self._public_base or ""
        if not base:
            return ""
        return "wss://" + base.split("://", 1)[-1] + setup.WS_PATH

    # --- required abstract methods ---

    async def send(
        self,
        chat_id: str,
        content: str,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> SendResult:
        # Nothing to deliver as text; audio goes out through the playback hooks.
        # This is the only place the reply carries its chat id, which the
        # end-of-call marker needs to avoid ending a different live call.
        call = self._calls.get(chat_id)
        if call is not None and END_CALL_MARKER and END_CALL_MARKER in (content or ""):
            call.end_after_reply = True
            logger.info("[plivo_voice] the agent asked to end call %s", chat_id)
            # The gateway delivers the audio before it calls send(), so the
            # checks in send_voice and finish_streaming_tts have already run
            # against a flag that did not exist yet. Act on it here, once the
            # reply has actually been heard.
            if call.last_reply_interrupted:
                logger.info("[plivo_voice] not ending call %s: the caller interrupted", chat_id)
                call.end_after_reply = False
            else:
                await self._finish_call_if_requested(call, interrupted=False)
        logger.debug("[plivo_voice] send() no-op for voice channel (chat_id=%s)", chat_id)
        return SendResult(success=True)

    def prepare_tts_text(self, text: str) -> str:
        """Remove the end-of-call marker before the reply is spoken.

        Hermes calls this on the whole-file speech path only. With streaming
        text-to-speech on, which is the recommended setting, it is not called at
        all and the marker is spoken. See the note on END_CALL_MARKER.
        """
        if END_CALL_MARKER and END_CALL_MARKER in text:
            text = text.replace(END_CALL_MARKER, " ").strip()
            # The prompt asks for the marker after a closing sentence, but a
            # model that emits it alone would leave nothing to say, and a caller
            # cannot tell deliberate dead air from a crash.
            if not text:
                text = CLOSING_WHEN_AGENT_SAYS_NOTHING
        return super().prepare_tts_text(text)

    async def hangup(self, chat_id: str, reason: str = "") -> bool:
        """End a live call and stop its session."""
        call = self._calls.get(chat_id)
        if call is None:
            return False
        logger.info("[plivo_voice] ending call %s%s", chat_id, f" ({reason})" if reason else "")
        call.interrupt = True
        ok = await setup.hangup_call(chat_id)
        try:
            async with call.ws_lock:
                await call.ws.close()
        except Exception:
            pass
        return ok

    def _on_stream_lost(self, chat_id: str) -> None:
        """The media socket died without a stop frame; reap the call.

        A grace period first, because ``keepCallAlive`` exists so a brief
        interruption can reconnect the same call on a new socket. A reconnect
        re-registers the chat id, which cancels the reap.
        """
        async def _reap() -> None:
            await asyncio.sleep(STREAM_LOST_GRACE_SECONDS)
            if chat_id in self._calls:
                logger.info("[plivo_voice] stream for %s reconnected; not ending it", chat_id)
                return
            logger.info(
                "[plivo_voice] media stream for %s was lost without a stop frame; "
                "reaping the Plivo call", chat_id,
            )
            if not await setup.hangup_call(chat_id):
                logger.warning(
                    "[plivo_voice] could not reap call %s; it may still be up", chat_id
                )
            self._callers.pop(chat_id, None)

        task = asyncio.create_task(_reap())
        self._reap_tasks.add(task)
        task.add_done_callback(self._reap_tasks.discard)

    async def _call_watchdog(self, call: CallSession) -> None:
        """End a call that has gone silent or run too long.

        The answer document asks Plivo to keep the call alive, so a caller who
        simply walks away stays connected until this ends it. Nothing else
        enforces either limit.
        """
        idle = self._settings.idle_timeout
        cap = self._settings.max_call_seconds
        while True:
            await asyncio.sleep(5)
            if self._calls.get(call.chat_id) is not call:
                return
            now = time.monotonic()
            if cap and now - call.started_at > cap:
                reason = "maximum call length reached"
            elif idle and not (call.speaking or call.streaming) and now - call.last_activity > idle:
                # Silence only counts while the agent is not the one talking.
                reason = "no activity from the caller"
            else:
                continue
            try:
                if await self.hangup(call.chat_id, reason):
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning(
                    "[plivo_voice] could not end call %s, retrying shortly: %s",
                    call.chat_id, exc,
                )
                continue
            # A failed hangup must not end the loop, because nothing else applies
            # either limit and the answer document asks Plivo to keep the call
            # alive. This once returned unconditionally, and only an exception
            # kept the loop going. setup.hangup_call turns every failure into
            # False rather than raising, so the ordinary way a Plivo outage
            # shows up here is the one case that was not covered.
            logger.warning(
                "[plivo_voice] could not end call %s (%s), retrying shortly",
                call.chat_id, reason,
            )

    async def _finish_call_if_requested(self, call: CallSession, *, interrupted: bool) -> None:
        """Hang up when the agent asked to, once the reply has been heard.

        Reached from three places because the gateway can deliver audio either
        side of ``send()``. Only one of them fires per turn, whichever learns of
        the request last, and the others find the flag already cleared. Holding
        ``turn_lock`` across the wait keeps a new reply from starting while the
        call is being torn down.
        """
        if not call.end_after_reply or interrupted:
            return
        async with call.turn_lock:
            waiting_since = time.monotonic()
            await call.await_playback(PLAYBACK_ACK_TIMEOUT)
            # The agent decided to finish from the transcript it had. Anything
            # the caller says after that is something the agent has not heard,
            # so the decision is stale and the call is not over.
            #
            # Barge-in cannot cover this. It only watches while a reply is
            # playing, and this window is the wait for Plivo to confirm playback
            # finished, which ran for 3.3s on the call that exposed it. The
            # caller was mid-sentence at 0.95 speech probability, 6.4 seconds of
            # their speech was endpointed one second before the hangup, and the
            # line was cut anyway.
            if call.caller_speaking_since(waiting_since):
                call.end_after_reply = False
                logger.info(
                    "[plivo_voice] not ending call %s, the caller is still speaking",
                    call.chat_id,
                )
                return
        await self.hangup(call.chat_id, "the agent finished the conversation")

    async def get_chat_info(self, chat_id: str) -> Dict[str, Any]:
        return {"name": chat_id, "type": "voice"}

    # --- outbound: streaming-TTS sink (gateway-driven, chunked providers) ---

    def _should_auto_tts_for_chat(self, chat_id: str) -> bool:
        # Opt every call into auto-TTS; otherwise the reply goes out as text and
        # the caller hears nothing.
        return True

    def supports_streaming_tts(self, chat_id: str, audio_format: AudioFormat) -> bool:
        """Whether to take the reply as chunks rather than as a finished file.

        ``audioop.ratecv`` rejects a
        chunk that does not hold a whole number of frames, and a provider
        streaming over HTTP splits wherever the transport breaks, so a 16-bit
        sample landing half in one chunk failed the conversion and every chunk
        was dropped. The sink opened and wrote nothing, which read as a
        gateway fault. ``Resampler._tail`` carries the partial sample across the
        boundary and the audio arrives.

        Still off by default, because the whole-file path is what every other
        Hermes platform uses and is far more exercised here. No bundled adapter
        implements this sink at all, so the consumer had no user before this
        plugin.

        Returning False makes the consumer bail at
        gateway/streaming_tts_consumer.py:223, before it opens the sink and
        without suppressing the whole-file path, so the reply arrives as a file.
        Set PLIVO_VOICE_STREAMING_TTS=true to stream instead.
        """
        return self._streaming_tts_enabled and chat_id in self._calls

    async def begin_streaming_tts(
        self,
        chat_id: str,
        audio_format: AudioFormat,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Optional[StreamingTTSHandle]:
        call = self._calls.get(chat_id)
        if call is None:
            logger.warning("[plivo_voice] begin_streaming_tts for unknown chat_id=%s", chat_id)
            return None
        logger.info("[plivo_voice] begin_streaming_tts chat_id=%s fmt=%dHz", chat_id, audio_format.sample_rate)
        call.out_resampler = audio_utils.Resampler(audio_format.sample_rate, audio_utils.PLIVO_SAMPLE_RATE)
        call.streaming = True
        call.begin_turn()
        call.handle = StreamingTTSHandle(chat_id=chat_id, audio_format=audio_format)
        return call.handle

    async def write_streaming_tts(self, handle: StreamingTTSHandle, chunk: bytes) -> None:
        call = self._calls.get(handle.chat_id)
        if call is None or handle.aborted or not call.streaming:
            return
        pcm8k = call.out_resampler.convert(chunk)
        if not pcm8k:
            return
        try:
            await call.ws_send(audio_streaming.play_audio(pcm8k))
        except Exception as exc:
            # The gateway's streaming consumer reads a raise as "this reply is
            # over" and aborts the stream, which is what has happened.
            call.streaming = False
            logger.error(
                "[plivo_voice] streaming playback to chat_id=%s failed after %s audio: %s",
                handle.chat_id, "some" if handle.audible else "no", exc,
            )
            raise PlaybackFailed(str(exc)) from exc
        call.audio_started = True
        call.playback.note_sent(len(pcm8k))
        if not handle.audible:
            logger.info("[plivo_voice] first TTS audio streamed to caller (chat_id=%s)", handle.chat_id)
        handle.audible = True

    async def finish_streaming_tts(self, handle: StreamingTTSHandle, *, interrupted: bool = False) -> None:
        call = self._calls.get(handle.chat_id)
        if call is None:
            return
        call.streaming = False
        call.last_activity = time.monotonic()
        call.last_reply_interrupted = interrupted
        # Honoured here on an ordering where send() runs before playback.
        await self._finish_call_if_requested(call, interrupted=interrupted)

    async def abort_streaming_tts(self, handle: StreamingTTSHandle, error: Optional[str] = None) -> None:
        handle.aborted = True
        call = self._calls.get(handle.chat_id)
        if call is None:
            return
        call.streaming = False
        if call.stream_id:
            with contextlib.suppress(Exception):
                await call.ws_send(audio_streaming.clear_audio(call.stream_id))

    # --- outbound: whole-file voice reply (non-streaming TTS providers) ---

    async def send_voice(
        self,
        chat_id: str,
        audio_path: str,
        caption: Optional[str] = None,
        reply_to: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        **kwargs,
    ) -> SendResult:
        """Play a whole-file TTS reply (e.g. the Edge TTS MP3) over the call.

        Decode to 8 kHz L16 and hand the paced playback to the session. The
        ``turn_lock`` serializes replies per call, and ``speaking`` is marked
        BEFORE the decode await so the media loop treats the decode window as
        agent-speech (barge-in watch, no endpointing) rather than endpointing
        a second utterance mid-decode.
        """
        call = self._calls.get(chat_id)
        if call is None or call.ws is None:
            return await super().send_voice(
                chat_id=chat_id, audio_path=audio_path, caption=caption,
                reply_to=reply_to, metadata=metadata, **kwargs,
            )
        frames = 0
        interrupted = False
        pcm8k = b""
        async with call.turn_lock:
            call.begin_turn()
            call.speaking = True
            try:
                try:
                    pcm8k = await decode_to_pcm8k(audio_path)
                except Exception as exc:
                    logger.error("[plivo_voice] send_voice decode failed for %s: %s", audio_path, exc)
                    return SendResult(success=False, error=str(exc))
                if not pcm8k:
                    return SendResult(success=False, error="decoded audio was empty")
                try:
                    frames, interrupted = await call.play_pcm8k(pcm8k)
                except PlaybackFailed as exc:
                    logger.error(
                        "[plivo_voice] the reply to chat_id=%s was not delivered: %s",
                        chat_id, exc,
                    )
                    return SendResult(success=False, error=str(exc))
            finally:
                call.speaking = False
                call.last_reply_interrupted = interrupted
                # Restart the idle clock, or a long reply ends the call the
                # moment playback finishes.
                call.last_activity = time.monotonic()
        logger.info(
            "[plivo_voice] send_voice streamed %d frames (%d bytes @8k) to chat_id=%s%s",
            frames, len(pcm8k), chat_id, " (interrupted)" if interrupted else "",
        )
        await self._finish_call_if_requested(call, interrupted=interrupted)
        return SendResult(success=True)

    # --- inbound: HTTP answer + media WebSocket ---

    def _verify_signature(self, request, params: Dict[str, str]) -> bool:
        if self._insecure_no_signature:
            return True
        auth_token = setup._get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
        if not auth_token:
            logger.error(
                "[plivo_voice] cannot verify the callback signature without PLIVO_AUTH_TOKEN. "
                "Set the token, or set PLIVO_VOICE_INSECURE_NO_SIGNATURE=true to accept "
                "unverified callbacks (development only)."
            )
            return False
        # Byte-match the URL Plivo signed, query included: it signs the
        # answer_url it was configured with, not the URL this process observes.
        answer_url = f"{self._public_base or ''}{setup.ANSWER_PATH}"
        if request.query_string:
            answer_url = f"{answer_url}?{request.query_string}"
        return utils.verify_request(request, params, auth_token, answer_url)

    def _report_allowlists(self) -> None:
        """State what each direction permits, once, at startup.

        Both lists are reported even when unset, because the two defaults differ
        and an operator who knows one does not therefore know the other.
        """
        if self._allowed_callers:
            logger.info(
                "[plivo_voice] %s permits %d number(s) to call the agent.",
                setup.ALLOWED_USERS_ENV, len(self._allowed_callers),
            )
        else:
            logger.info(
                "[plivo_voice] %s is unset, so %s", setup.ALLOWED_USERS_ENV,
                setup.describe_unlisted_callers(),
            )
        if self._allowed_destinations:
            logger.info(
                "[plivo_voice] %s permits the agent to call %d number(s).",
                setup.ALLOWED_DESTINATIONS_ENV, len(self._allowed_destinations),
            )
        else:
            logger.info(
                "[plivo_voice] %s is unset, so the agent cannot place a call. Set it to a "
                "comma-separated list of numbers to allow outbound. The inbound list does "
                "not grant outbound.", setup.ALLOWED_DESTINATIONS_ENV,
            )
        for env_name, numbers in (
            (setup.ALLOWED_USERS_ENV, self._allowed_callers),
            (setup.ALLOWED_DESTINATIONS_ENV, self._allowed_destinations),
        ):
            # A plus is cosmetic. This plugin compares with it stripped, and
            # resolved_allowlist_user_ids gives the gateway the stripped form for
            # the literal comparison it runs itself.
            if prefixed := sorted(n for n in numbers if n.startswith("+")):
                logger.info(
                    "[plivo_voice] %s has %d entry(s) written with a leading plus (%s). They "
                    "match either way, and digits only is the documented form.",
                    env_name, len(prefixed),
                    ", ".join(utils.loggable_number(n) for n in prefixed),
                )
            # No wildcard exists, so a star is a literal that matches no number.
            # On the outbound list that reads as "allow everything" and does the
            # exact opposite, which is worth naming rather than leaving silent.
            if "*" in numbers:
                logger.warning(
                    "[plivo_voice] %s contains a bare * , which is matched literally and "
                    "therefore matches nothing. List the numbers instead.", env_name,
                )

    @property
    def enforces_own_access_policy(self) -> bool:
        """Whether this plugin decides access rather than the gateway.

        Direction is only visible here. The gateway is handed one env var name
        and compares the principal against it, so it cannot tell a caller
        dialling in from a number the agent dialled, and one list had to serve
        both. Owning the decision is what makes the two lists independent.

        False while both lists are empty, which leaves an unconfigured install
        behaving exactly as it did before this existed.
        """
        return bool(self._allowed_callers or self._allowed_destinations)

    @property
    def dm_policy(self) -> str:
        """The gateway trusts an own-policy adapter only under "allowlist".

        Reporting "open" would fall through to the gateway's default deny, so
        the honest value while a list exists is "allowlist". Note that
        ``_is_dm_allowed`` is deliberately not defined. The gateway would call
        it with the number alone, and a direction-blind second opinion would
        refuse a caller this plugin had already admitted, leaving an answered
        call that never replies.
        """
        return "allowlist" if self.enforces_own_access_policy else "open"

    @property
    def _dm_policy(self) -> str:
        """The name the gateway reads. ``dm_policy`` alone is never looked at."""
        return self.dm_policy

    def resolved_allowlist_user_ids(self) -> set:
        """Both lists in the form Plivo reports a number, for the gateway.

        The gateway compares the raw ``PLIVO_VOICE_ALLOWED_USERS`` entries against
        the caller literally, so ``+14155550100`` never matches the
        ``14155550100`` Plivo sends. The call is answered and every turn is then
        refused, which the caller hears as silence. It adds whatever this returns
        to the list it compares against.

        Destinations are included because the gateway holds an outbound call to
        the inbound list too. That lets nobody extra in, since the answer webhook
        has already checked the number against the list for its direction.
        """
        return {
            digits for n in self._allowed_callers | self._allowed_destinations
            if (digits := n.lstrip("+"))
        }

    def _caller_allowed(self, caller: str, *, outbound: bool = False) -> bool:
        """Whether this number is permitted in this direction.

        The two lists never consult each other. A number in both is allowed
        both ways, and a number in neither is refused both ways.
        """
        if outbound:
            # Empty refuses. An outbound call costs money and rings a stranger,
            # and anything that can reach the model could ask for one.
            allowed = self._allowed_destinations
            if not allowed:
                return False
        else:
            allowed = self._allowed_callers
            if not allowed:
                # The gateway refuses a caller nobody listed, after the call is
                # connected and without a word. Asking the same question here
                # turns that silence into a spoken refusal.
                return setup.gateway_admits(caller)
        # Plivo reports digits with no plus. Comparing with it stripped on both
        # sides accepts an entry written either way.
        return caller in allowed or caller.lstrip("+") in {n.lstrip("+") for n in allowed}

    def _at_capacity(self) -> bool:
        """Whether another call would exceed the concurrent-call limit.

        Counted over the calls holding audio resources rather than the answer
        callbacks seen, so a caller who hangs up before streaming frees the slot
        without waiting for anything to expire.
        """
        if not self._max_concurrent:
            return False
        return self._calls_in_flight() >= self._max_concurrent

    def _calls_in_flight(self) -> int:
        """Calls holding resources, plus those answered and owed a stream.

        A call reaches ``_calls`` only when its start frame arrives, which is
        well after the answer webhook returns. Counting live calls alone let a
        burst of simultaneous callers past the cap together, which is the case
        the cap exists for. An unclaimed token is an answered call whose stream
        has not opened yet.
        """
        now = time.monotonic()
        pending = sum(
            1 for expiry, claimed in self._stream_tokens.values()
            if not claimed and expiry > now
        )
        return len(self._calls) + pending

    def _mint_stream_token(self) -> str:
        now = time.monotonic()
        self._stream_tokens = {
            t: v for t, v in self._stream_tokens.items() if v[0] > now
        }
        token = secrets.token_urlsafe(24)
        self._stream_tokens[token] = (now + STREAM_TOKEN_TTL_SECONDS, False)
        return token

    def _prune_callers(self) -> None:
        """Drop numbers that no stream can still claim.

        A call is normally forgotten when its media socket closes. One that is
        answered but never streamed, where the caller hung up in between, would
        otherwise hold a phone number in memory for the lifetime of the gateway.

        A call in progress is never pruned. The token TTL is shorter than the
        maximum call length, and the caller's number is the principal the
        gateway authorizes against, so dropping it under a live call would deny
        that call its own reconnect.
        """
        cutoff = time.monotonic() - STREAM_TOKEN_TTL_SECONDS
        stale = [
            k for k, (_, seen) in self._callers.items()
            if seen < cutoff and k not in self._calls
        ]
        for key in stale:
            self._callers.pop(key, None)
        if stale:
            logger.debug("[plivo_voice] dropped %d unclaimed caller entries", len(stale))

    def _prune_answered(self) -> None:
        """Forget legs that can no longer be re-answered.

        Bounded by the longest a call may run, because after that the leg is
        gone and the same record would only make a genuinely new call look like
        a reconnect. Plivo call UUIDs are unique, so the window is generous
        rather than exact.
        """
        cutoff = time.monotonic() - max(self._settings.max_call_seconds, 600.0)
        for key in [k for k, seen in self._answered.items() if seen < cutoff]:
            self._answered.pop(key, None)

    def _stream_token_valid(self, token: Optional[str]) -> bool:
        entry = self._stream_tokens.get(token or "")
        if not entry or entry[0] <= time.monotonic():
            return False
        # Marked as claimed rather than consumed. keepCallAlive can reconnect the
        # same call's stream within the TTL and that reconnect must be allowed,
        # but a claimed token no longer counts against the concurrency cap.
        self._stream_tokens[token or ""] = (entry[0], True)
        return True

    async def _handle_answer(self, request):
        from aiohttp import web

        try:
            form = await request.post()
        except Exception:
            form = {}
        # POST body only. The signed URL already carries the query, and folding
        # the query in here would sign those keys twice.
        params = {k: str(v) for k, v in dict(form).items()}

        if not self._verify_signature(request, params):
            logger.warning("[plivo_voice] rejecting answer callback with an invalid signature")
            return web.Response(status=403, text="invalid signature")

        # Plivo reports Direction on the answer callback. On an outbound leg the
        # remote party is To, since From is our own number, and the remote party
        # is what the allowlist checks and what the gateway authorizes against.
        outbound = params.get("Direction", "").lower().startswith("outbound")
        caller = params.get("To" if outbound else "From", "")
        call_uuid = params.get("CallUUID", "")
        if outbound:
            logger.info(
                "[plivo_voice] answering an outbound call to %s",
                utils.loggable_number(caller),
            )
        if not self._caller_allowed(caller, outbound=outbound):
            # Naming the direction and the variable, because the two lists are
            # separate and a rejection is otherwise indistinguishable between
            # them. Plivo omitting Direction reads as inbound, so an outbound
            # leg would be checked against From, which is our own number and in
            # neither list, and the raw value is logged to make that visible.
            which = setup.ALLOWED_DESTINATIONS_ENV if outbound else setup.ALLOWED_USERS_ENV
            logger.warning(
                "[plivo_voice] refusing %s call for %s, which %s does not list "
                "(Plivo reported Direction=%r)",
                "outbound" if outbound else "inbound",
                utils.loggable_number(caller), which, params.get("Direction", ""),
            )
            message = (
                "This number is not authorised to be called by this agent."
                if outbound
                else "This number is not authorised to reach this agent."
            )
            return web.Response(
                text=audio_streaming.hangup_xml(message),
                content_type="application/xml",
            )
        if self._at_capacity():
            logger.warning(
                "[plivo_voice] turning a call away: %d calls are already in progress and "
                "PLIVO_VOICE_MAX_CONCURRENT_CALLS is %d",
                len(self._calls), self._max_concurrent,
            )
            return web.Response(
                text=audio_streaming.hangup_xml(AT_CAPACITY_MESSAGE),
                content_type="application/xml",
            )
        if call_uuid and caller:
            self._prune_callers()
            self._callers[call_uuid] = (caller, time.monotonic())
        reanswered = False
        if call_uuid:
            self._prune_answered()
            reanswered = call_uuid in self._answered
            self._answered[call_uuid] = time.monotonic()
        if reanswered:
            # A dropped socket rejoins its own call through this path, so a fresh
            # stream is right. A second opening is not, the conversation is live.
            logger.info(
                "[plivo_voice] re-answering call %s; resuming it rather than opening it",
                call_uuid,
            )
        elif outbound and call_uuid:
            # Read here rather than at the start frame, because the record is
            # removed as it is read and the first answer for a leg is the one
            # place that happens exactly once.
            purpose = setup.take_call_purpose(call_uuid)
            self._openings[call_uuid] = (
                OPENING_WITH_A_PURPOSE.format(purpose=purpose)
                if purpose else OPENING_WITHOUT_A_PURPOSE
            )

        token = self._mint_stream_token()
        return web.Response(
            text=audio_streaming.answer_xml(f"{self._public_ws_url}?t={token}"),
            content_type="application/xml",
        )

    async def _handle_media_ws(self, request):
        from aiohttp import web

        if not self._stream_token_valid(request.query.get("t")):
            logger.warning("[plivo_voice] rejecting a media stream with a missing or expired token")
            return web.Response(status=403, text="invalid stream token")
        return await run_media_ws(
            request,
            settings=self._settings,
            calls=self._calls,
            endpointer_factory=self._make_endpointer,
            on_utterance=self._transcribe_and_dispatch,
            on_dtmf=self._dispatch_dtmf,
            caller_for=lambda cid: (self._callers.get(cid) or (None, 0))[0],
            on_call_start=self._on_call_start,
            on_call_end=lambda cid: self._callers.pop(cid, None),
            on_stream_lost=self._on_stream_lost,
        )

    def _on_call_start(self, call: CallSession) -> None:
        """Start the watchdog, and open the conversation on an outbound leg."""
        call.spawn(self._call_watchdog(call))
        opening = self._openings.pop(call.chat_id, "")
        if opening:
            call.spawn(self._open_the_conversation(call, opening))

    async def _open_the_conversation(self, call: CallSession, opening: str) -> None:
        """Speak first, unless the person who answered speaks first.

        Inbound calls need none of this, because whoever dialled speaks first.
        Outbound reverses the convention, and without an opening the callee hears
        silence and hangs up., forty-three seconds of it.

        The grace period exists because someone who has just answered usually
        says "hello" themselves. Talking over that is worse than a moment of
        quiet, so their speech wins and the normal turn loop takes over.
        """
        await asyncio.sleep(OPENING_GRACE_SECONDS)
        if self._calls.get(call.chat_id) is not call:
            return
        if call.caller_spoke_at:
            logger.info(
                "[plivo_voice] not opening call %s, the person who answered spoke "
                "first", call.chat_id,
            )
            return
        logger.info("[plivo_voice] opening the conversation on %s", call.chat_id)
        await self._dispatch_to_agent(call, opening)

    async def _dispatch_dtmf(self, call: CallSession, digit: str) -> None:
        """Relay a keypad press to the agent as a turn of the conversation."""
        logger.info("[plivo_voice] caller pressed %s (chat_id=%s)", digit, call.chat_id)
        call.last_activity = time.monotonic()
        await self._dispatch_to_agent(
            call, f"The caller pressed {digit} on the phone keypad."
        )

    def _make_endpointer(self):
        return audio_utils.make_endpointer(
            self._stt_rate,
            prob_threshold=self._vad_prob,
        )

    async def _transcribe_and_dispatch(self, call: CallSession, utt_pcm: bytes) -> None:
        # A clip that was mostly not speech produces invented text rather than a
        # transcript, so it is dropped before reaching speech-to-text.
        ratio = getattr(call.endpointer, "last_speech_ratio", 1.0)
        if ratio < self._settings.min_speech_ratio:
            logger.info(
                "[plivo_voice] skipping an utterance that was %.0f%% speech (below %.0f%%)",
                ratio * 100, self._settings.min_speech_ratio * 100,
            )
            return
        try:
            text = await asyncio.to_thread(self._transcribe, utt_pcm)
        except Exception:
            logger.exception("[plivo_voice] transcription failed")
            return
        if not text:
            logger.info("[plivo_voice] empty transcript (silence or STT returned nothing)")
            return
        # Recognition runs on an uninterruptible worker, so a result can outlive
        # the call.
        if self._calls.get(call.chat_id) is not call:
            logger.info(
                "[plivo_voice] discarding a transcript that arrived after call %s ended",
                call.chat_id,
            )
            return
        # Conversation content stays at DEBUG; INFO keeps the operator signal.
        logger.info("[plivo_voice] heard a turn chat_id=%s (%d chars)", call.chat_id, len(text))
        logger.debug("[plivo_voice] transcript chat_id=%s: %s", call.chat_id, text[:120])
        await self._dispatch_to_agent(call, text)

    async def _dispatch_to_agent(self, call: CallSession, text: str) -> None:
        # The caller is the principal, and the gateway matches its own allowlist
        # against user_id. A call id here means a configured allowlist can never
        # match, which denies every caller it names. Falling back to the call id
        # when the number is absent keeps that allowlist closed rather than open.
        principal = call.caller_number or call.chat_id
        source = self.build_source(
            chat_id=call.chat_id,
            chat_name=call.chat_id,
            chat_type="voice",
            user_id=principal,
            user_name=principal,
        )
        # VOICE, not TEXT: the gateway only wires auto-TTS for voice input.
        event = MessageEvent(
            text=text,
            message_type=MessageType.VOICE,
            source=source,
            # Per-turn nudge so replies stay short and speakable for TTS.
            channel_prompt=VOICE_CHANNEL_PROMPT or None,
        )
        logger.info("[plivo_voice] dispatching to agent (handle_message)")
        call.spawn(self.handle_message(event))

    def _transcribe(self, utt_pcm: bytes) -> str:
        """Blocking STT via Hermes' transcribe_audio on a temp WAV."""
        from tools.transcription_tools import transcribe_audio

        # Lift quiet telephony audio to a consistent level so STT does not
        # starve and hallucinate on near-silence.
        utt_pcm = audio_utils.normalize_peak(utt_pcm, self._stt_norm_peak)
        wav = _pcm16_to_wav_bytes(utt_pcm, self._stt_rate)
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tf:
            tf.write(wav)
            tf.flush()
            result = transcribe_audio(tf.name)
        # Hermes' redaction masks numbers and keys, not speech, so report shape.
        logger.debug(
            "[plivo_voice] speech-to-text returned %s (%d chars)",
            type(result).__name__,
            len(str(result or "")),
        )
        if isinstance(result, dict):
            return (result.get("transcript") or result.get("text") or "").strip()
        return str(result or "").strip()


# --- plugin glue ---

def _build_adapter(config):
    return PlivoVoiceAdapter(config)


def _is_connected(config) -> bool:
    """Whether the plugin has what it needs to answer a call.

    The public URL is provisioned by the plugin, so it is not a precondition.
    The three credentials are, and reporting "connected" without them sends a
    user with a typo looking in the wrong place.
    """
    return all(setup._get_scoped_secret(name, "") for name in REQUIRED_ENV)


FFMPEG_HINT = (
    "ffmpeg was not found on PATH. It converts whole-file text-to-speech output into the "
    "format Plivo streams, so replies from a non-streaming provider cannot be played "
    "without it. Install it with 'brew install ffmpeg' on macOS or 'apt install ffmpeg' "
    "on Debian and Ubuntu. A streaming text-to-speech provider does not require it."
)


def _check_requirements() -> bool:
    """Dependency check the gateway runs before instantiating the adapter.

    A missing ffmpeg is reported rather than treated as fatal, since only the
    non-streaming playback path requires it. A streaming text-to-speech provider
    hands over PCM directly, and speech-to-text is fed a WAV built here.

    The voice activity model is fatal, because every call needs it to decide when
    the caller has stopped speaking and there is no second way to do that.
    Checking it here means a missing model is reported once at startup rather than
    failing the first call to arrive.
    """
    try:
        import aiohttp  # noqa: F401
    except ImportError:
        logger.error("[plivo_voice] aiohttp is missing. Reinstall the plugin with pip.")
        return False
    if shutil.which("ffmpeg") is None:
        logger.warning("[plivo_voice] %s", FFMPEG_HINT)
    try:
        audio_utils.make_endpointer(DEFAULT_STT_RATE)
    except Exception as exc:
        logger.error("[plivo_voice] %s", exc)
        return False
    return True


def register(ctx) -> None:
    # No outbound tool here. The Plivo tools plugin owns make_call, and this
    # plugin only tells it where an agent-placed call should be answered, via
    # hermes_plivo_voice.package_utils. Shipping a second tool would mean two
    # implementations of the same thing, drifting apart.
    ctx.register_platform(
        name=PLATFORM_NAME,
        label="Plivo Voice",
        adapter_factory=_build_adapter,
        check_fn=_check_requirements,
        is_connected=_is_connected,
        install_hint="pip install hermes-plivo-phone-gateway",
        required_env=REQUIRED_ENV,
        allowed_users_env=setup.ALLOWED_USERS_ENV,
        pii_safe=True,
        emoji="📞",
    )
