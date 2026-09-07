"""Regression tests for the five defects the review found in the call lifecycle.

Every one of them passed the whole suite before these existed, and one was
visible in a production call log, so each test drives the real ordering rather
than the ordering the code would prefer.
"""

import asyncio
import inspect
import json
import unittest
from unittest.mock import patch

from aiohttp import web

from hermes_plivo_voice import adapter, audio_streaming


class _Cfg:
    enabled = True
    token = ""
    api_key = ""

    def __init__(self) -> None:
        self.extra: dict = {}


class _WS:
    def __init__(self) -> None:
        self.sent: list = []
        self.closed = False

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


def _adapter():
    with (
        patch.object(adapter, "Platform", lambda n: n),
        patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
    ):
        a = adapter.PlivoVoiceAdapter(_Cfg())
    a._calls = {}
    return a


def _async_stub(record=None, result=True):
    """An awaitable stand-in that records the calls it received."""
    async def _stub(*args, **kwargs):
        if record is not None:
            record.append(args[0] if args else None)
        return result
    return _stub


def _session(a, chat_id="c1"):
    call = adapter.CallSession(chat_id=chat_id, ws=_WS(), stream_id="s1")
    call.started_at = call.last_activity = 0.0
    a._calls[chat_id] = call
    return call


class EndCallOrderingTests(unittest.TestCase):
    """F1: the gateway plays the audio, then calls send(). The marker has to be
    acted on in send(), because the earlier checks have already run."""

    def test_the_marker_ends_the_call_it_arrived_on(self):
        async def go():
            a = _adapter()
            call = _session(a)
            call.last_reply_interrupted = False
            ended = []
            with (
                patch.object(a, "hangup", _async_stub(ended)),
                patch.object(adapter.CallSession, "await_playback", _async_stub()),
            ):
                await a.send("c1", f"Goodbye. {adapter.END_CALL_MARKER}")
            self.assertEqual(ended, ["c1"], "the call was not ended on its own turn")

        asyncio.run(go())

    def test_an_interrupted_goodbye_does_not_end_the_call(self):
        async def go():
            a = _adapter()
            call = _session(a)
            call.last_reply_interrupted = True
            ended = []
            with patch.object(a, "hangup", _async_stub(ended)):
                await a.send("c1", f"Goodbye. {adapter.END_CALL_MARKER}")
            self.assertEqual(ended, [], "ended a call the caller had talked over")
            self.assertFalse(call.end_after_reply, "the request was left set for a later turn")

        asyncio.run(go())

    def test_a_reply_without_the_marker_never_ends_the_call(self):
        async def go():
            a = _adapter()
            _session(a)
            ended = []
            with patch.object(a, "hangup", _async_stub(ended)):
                await a.send("c1", "Here is the answer you asked for.")
            self.assertEqual(ended, [])

        asyncio.run(go())

    def test_a_reply_never_inherits_the_previous_turn_end_request(self):
        """F34: the flag was never cleared, so it fired on the following turn.

        Asserted on the state a turn starts with rather than on the source text,
        so moving the reset into begin_turn cannot pass a grep while the
        behaviour regresses.
        """
        async def go():
            a = _adapter()
            call = _session(a)
            for start_a_turn in (
                lambda: a.begin_streaming_tts("c1", adapter.AudioFormat(sample_rate=24000)),
                lambda: a.send_voice("c1", "/tmp/reply.mp3"),
            ):
                call.end_after_reply = True
                call.interrupt = True
                call.barge_frames = 9
                with (
                    patch.object(adapter, "decode_to_pcm8k", _async_stub(result=b"")),
                    patch.object(a, "hangup", _async_stub()),
                ):
                    await start_a_turn()
                self.assertFalse(
                    call.end_after_reply, "the turn inherited an end request"
                )
                self.assertFalse(call.interrupt, "the turn inherited barge-in state")
                self.assertEqual(call.barge_frames, 0)

        asyncio.run(go())



class _ScriptedWS:
    """Stands in for the media WebSocket, replaying a fixed list of frames."""

    ws_protocol = "audio.drachtio.org"

    def __init__(self, frames):
        self._frames = list(frames)
        self.sent: list = []
        self.closed = False

    async def prepare(self, request):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            raise StopAsyncIteration
        return type("Msg", (), {"type": web.WSMsgType.TEXT, "data": self._frames.pop(0)})()

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


class PlaybackAckTests(unittest.TestCase):
    """F3/F37: frames are paced ahead of real time, so 'sent' is not 'heard'."""

    def test_checkpoint_exists_and_names_the_mark(self):
        import json

        frame = json.loads(audio_streaming.checkpoint("s1", "turn-3"))
        self.assertEqual(frame["event"], "checkpoint")
        self.assertEqual(frame["name"], "turn-3")

    def test_the_ack_events_are_parsed_not_dropped(self):
        import json

        played = audio_streaming.parse_frame(
            json.dumps({"event": "playedStream", "streamId": "s1", "name": "turn-3"})
        )
        self.assertEqual(played.event, "playedStream")
        self.assertEqual(played.name, "turn-3")
        cleared = audio_streaming.parse_frame(
            json.dumps({"event": "clearedAudio", "streamId": "s1"})
        )
        self.assertEqual(cleared.event, "clearedAudio")

    def test_a_playedstream_frame_reaches_the_playback_tracker(self):
        """Driven rather than grepped: the string appearing in the source says
        nothing about the handler still doing its job."""
        acked: list = []

        async def go():
            calls: dict = {}
            frames = [
                json.dumps({"event": "start", "start": {"callId": "cu-1", "streamId": "s1"}}),
                json.dumps({"event": "playedStream", "streamId": "s1", "name": "turn-1"}),
            ]
            ws = _ScriptedWS(frames)

            def arm(call):
                call.playback.note_acked = lambda name: acked.append(name)

            with patch.object(web, "WebSocketResponse", lambda **kw: ws):
                await adapter.run_media_ws(
                    object(),
                    settings=adapter.SessionSettings(),
                    calls=calls,
                    endpointer_factory=lambda: adapter.audio_utils.make_endpointer(16000),
                    on_utterance=lambda call, pcm: asyncio.sleep(0),
                    on_call_start=arm,
                )

        asyncio.run(go())
        self.assertEqual(acked, ["turn-1"], "the ack never reached the tracker")

    def test_await_playback_sends_a_checkpoint_and_waits_for_the_ack(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_WS(), stream_id="s1")
            waiter = asyncio.ensure_future(call.await_playback(5.0))
            await asyncio.sleep(0)
            self.assertTrue(
                any("checkpoint" in s for s in call.ws.sent), "no checkpoint was sent"
            )
            call.playback.note_acked(call.playback.mark)
            self.assertTrue(await waiter, "the ack did not release the wait")

        asyncio.run(go())

    def test_a_missing_ack_times_out_rather_than_wedging_the_call(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_WS(), stream_id="s1")
            self.assertFalse(await call.await_playback(0.05))

        asyncio.run(go())


class LostStreamTests(unittest.TestCase):
    """F4: keepCallAlive keeps the Plivo leg up when the socket dies."""

    def test_a_stop_frame_means_no_reaping(self):
        call = adapter.CallSession(chat_id="c1", ws=_WS())
        call.saw_stop = True
        self.assertFalse(adapter.should_reap_stream(call),
                         "would end a call the caller had already hung up")

    def test_a_socket_death_without_a_stop_frame_is_reaped(self):
        call = adapter.CallSession(chat_id="c1", ws=_WS())
        self.assertTrue(adapter.should_reap_stream(call),
                        "a dropped socket would leave the Plivo call up and billing")

    def test_the_media_loop_consults_that_decision(self):
        source = inspect.getsource(adapter.run_media_ws)
        self.assertIn("should_reap_stream(call)", source)

    def test_the_media_loop_reports_a_lost_stream_to_the_adapter(self):
        source = inspect.getsource(adapter.PlivoVoiceAdapter._handle_media_ws)
        self.assertIn("on_stream_lost", source)

    def test_a_reconnect_cancels_the_reap(self):
        async def go():
            a = _adapter()
            with patch.object(adapter, "STREAM_LOST_GRACE_SECONDS", 0.05):
                hung = []
                with patch.object(adapter.setup, "hangup_call", _async_stub(hung)):
                    a._on_stream_lost("c1")
                    _session(a, "c1")  # the reconnect re-registers before the grace ends
                    await asyncio.sleep(0.2)
                self.assertEqual(hung, [], "reaped a call that had reconnected")

        asyncio.run(go())

    def test_an_unclaimed_stream_ends_the_plivo_call(self):
        async def go():
            a = _adapter()
            with patch.object(adapter, "STREAM_LOST_GRACE_SECONDS", 0.05):
                hung = []
                with patch.object(adapter.setup, "hangup_call", _async_stub(hung)):
                    a._on_stream_lost("c1")
                    await asyncio.sleep(0.2)
                self.assertEqual(hung, ["c1"], "a lost call was left up and billing")

        asyncio.run(go())


class ProvisioningStatusTests(unittest.TestCase):
    """F7: two of three writes reported success without reading their status."""

    def test_every_provisioning_write_checks_its_status(self):
        from hermes_plivo_voice import setup

        source = inspect.getsource(setup.auto_wire)
        # No write may be followed by a bare read that discards the outcome.
        self.assertNotIn("await r.read()", source,
                         "a provisioning write still ignores its HTTP status")
        self.assertGreaterEqual(source.count("status not in"), 2)


if __name__ == "__main__":
    unittest.main()


class MarkerOnlyReplyTests(unittest.TestCase):
    """A reply that is nothing but the marker used to strip to an empty string,
    which the gateway rejected as 'Empty text after markdown cleanup' and the
    caller experienced as dead air before the line dropped."""

    def _spoken(self, reply):
        a = _adapter()
        with patch.object(adapter.BasePlatformAdapter, "prepare_tts_text", lambda self, t: t):
            return a.prepare_tts_text(reply)

    def test_a_marker_only_reply_still_says_something(self):
        for reply in (adapter.END_CALL_MARKER, f"  {adapter.END_CALL_MARKER} "):
            self.assertTrue(self._spoken(reply).strip(), f"nothing to speak for {reply!r}")

    def test_a_normal_closing_is_left_alone(self):
        self.assertEqual(self._spoken(f"Goodbye now. {adapter.END_CALL_MARKER}"), "Goodbye now.")

    def test_the_marker_never_reaches_the_caller(self):
        for reply in (adapter.END_CALL_MARKER, f"Bye. {adapter.END_CALL_MARKER}"):
            self.assertNotIn(adapter.END_CALL_MARKER, self._spoken(reply))


class ReapLoggingTests(unittest.TestCase):
    """A caller who hangs up before Plivo sends a stop frame is the common case,
    and the reap that follows must not report it as a failure."""

    def test_an_already_ended_call_is_not_an_error(self):
        from hermes_plivo_voice import setup

        class _Resp:
            status = 404

            async def text(self):
                return '{"error": "call not found"}'

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _Session:
            def __init__(self, *a, **kw):
                pass

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def delete(self, *a, **kw):
                return _Resp()

        async def go():
            import aiohttp
            with (
                patch.object(aiohttp, "ClientSession", _Session),
                patch.object(setup, "_get_scoped_secret", lambda n, d=None: "x"),
            ):
                return await setup.hangup_call("already-gone")

        self.assertTrue(
            asyncio.run(go()),
            "a call that had already ended was reported as a failed hangup",
        )

    def test_the_reap_only_warns_when_the_hangup_really_failed(self):
        import inspect

        source = inspect.getsource(adapter.PlivoVoiceAdapter._on_stream_lost)
        self.assertIn("if not await setup.hangup_call", source)


class AckObservabilityTests(unittest.TestCase):
    """The playedStream ack is an unverified assumption about Plivo's behaviour,
    so both outcomes have to be visible in a default run rather than at DEBUG."""

    def test_a_missing_ack_warns_rather_than_degrading_quietly(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_WS(), stream_id="s1")
            with self.assertLogs("hermes_plivo_voice.adapter", level="WARNING") as caught:
                self.assertFalse(await call.await_playback(0.2))
            self.assertTrue(
                any("did not acknowledge playback" in line for line in caught.output),
                "a missing ack left no trace at WARNING",
            )
        asyncio.run(go())

    def test_a_received_ack_is_visible_at_info(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_WS(), stream_id="s1")
            with self.assertLogs("hermes_plivo_voice.adapter", level="INFO") as caught:
                waiter = asyncio.ensure_future(call.await_playback(5.0))
                await asyncio.sleep(0.05)
                call.playback.note_acked(call.playback.mark)
                self.assertTrue(await waiter)
            self.assertTrue(
                any("playback confirmed" in line for line in caught.output),
                "a successful ack left no trace at INFO",
            )
        asyncio.run(go())


class ListeningHeartbeatTests(unittest.TestCase):
    """The diagnostic that made the 2026-08-27 13:19 failure diagnosable.

    That call logged one endpointed utterance, a steady fifty media frames a
    second for sixty-three seconds, and a single rms_max for the whole call.
    None of that distinguishes a silent inbound track from a detector that is
    not firing, so there was nothing to reason from. A diagnostic that quietly
    stops reporting is worse than none, which is what this guards.
    """

    def _run(self, *, frames, heartbeat):
        """Drive the media loop with real audio and collect the heartbeat lines."""
        import base64
        import json

        lines: list = []

        def note(msg, *args):
            if "listening on" in msg:
                lines.append(msg % args)

        async def go():
            calls: dict = {}
            script = [json.dumps({
                "event": "start",
                "start": {"callId": "cu-1", "streamId": "s1"},
            })]
            for pcm in frames:
                script.append(json.dumps({
                    "event": "media", "streamId": "s1",
                    "media": {"payload": base64.b64encode(pcm).decode()},
                }))
            ws = _ScriptedWS(script)
            with (
                patch.object(web, "WebSocketResponse", lambda **kw: ws),
                patch.object(adapter, "MEDIA_HEARTBEAT_SECONDS", heartbeat),
                patch.object(adapter.logger, "info", note),
            ):
                await adapter.run_media_ws(
                    object(),
                    settings=adapter.SessionSettings(),
                    calls=calls,
                    endpointer_factory=lambda: adapter.audio_utils.make_endpointer(16000),
                    on_utterance=lambda call, pcm: asyncio.sleep(0),
                )

        asyncio.run(go())
        return lines

    def test_it_reports_the_level_of_the_audio_actually_arriving(self):
        loud = (b"\x40\x10" * 160)  # a steady non-zero level, 20 ms at 8 kHz
        lines = self._run(frames=[loud] * 20, heartbeat=0.0)
        self.assertTrue(lines, "no heartbeat was logged at all")
        self.assertIn("rms mean", lines[0])
        self.assertIn("rms mean 4160", lines[0])
        self.assertNotIn("rms mean 0 ", lines[-1],
                         "reported silence while non-zero audio was arriving")

    def test_silence_is_reported_as_silence(self):
        lines = self._run(frames=[b"\x00\x00" * 160] * 20, heartbeat=0.0)
        self.assertTrue(lines)
        self.assertIn("rms mean 0 max 0", lines[-1],
                      "a silent inbound track has to be visible as silence")

    def test_it_names_the_speech_probability_and_the_reply_state(self):
        lines = self._run(frames=[b"\x00\x10" * 160] * 20, heartbeat=0.0)
        self.assertIn("speech probability max", lines[0])
        self.assertIn("in_speech=", lines[0])
        self.assertIn("reply_in_flight=", lines[0])

    def test_it_reports_peaks_and_the_barge_streak_rather_than_the_last_frame(self):
        """The last frame of a ten-second window is almost always silence.

        Reporting its probability made the heartbeat useless for the question it
        exists to answer, which is whether the caller was heard at all while the
        agent was speaking. A caller reporting that interruption does not work
        needs the peak probability, how many frames cleared the threshold, and
        how close the consecutive-frame counter came to firing.
        """
        lines = self._run(frames=[b"\x00\x10" * 160] * 20, heartbeat=0.0)
        self.assertIn("rms mean", lines[0])
        self.assertIn("max", lines[0])
        self.assertIn("frames over", lines[0])
        self.assertIn("barge_run", lines[0])
        self.assertNotIn("last speech probability", lines[0],
                         "the last frame's probability is what made this unreadable")

    def test_it_stays_quiet_when_the_window_has_not_elapsed(self):
        loud = (b"\x40\x10" * 160)
        self.assertEqual(
            self._run(frames=[loud] * 20, heartbeat=3600.0), [],
            "the heartbeat fired inside its own interval, so a call would be spammed",
        )


class CallerSpeechTimestampTests(unittest.TestCase):
    """The media loop is what actually records caller speech.

    Setting the field by hand in a test proved nothing: removing the assignment
    from the media loop left the whole suite green, which is how end-of-call
    could have shipped unable to see a talking caller.
    """

    def _drive(self, frames):
        import base64
        import json

        seen = {}

        async def go():
            calls: dict = {}
            script = [json.dumps({
                "event": "start", "start": {"callId": "cu-1", "streamId": "s1"},
            })]
            for pcm in frames:
                script.append(json.dumps({
                    "event": "media", "streamId": "s1",
                    "media": {"payload": base64.b64encode(pcm).decode()},
                }))
            ws = _ScriptedWS(script)

            def capture(call):
                seen["call"] = call

            with patch.object(web, "WebSocketResponse", lambda **kw: ws):
                await adapter.run_media_ws(
                    object(),
                    settings=adapter.SessionSettings(),
                    calls=calls,
                    endpointer_factory=lambda: _AlwaysSpeech(16000),
                    on_utterance=lambda call, pcm: asyncio.sleep(0),
                    on_call_start=capture,
                )

        asyncio.run(go())
        return seen["call"]

    def test_caller_speech_stamps_caller_spoke_at(self):
        call = self._drive([b"\x40\x10" * 160] * 10)
        self.assertGreater(
            call.caller_spoke_at, 0.0,
            "the media loop never recorded that the caller spoke",
        )

    def test_silence_leaves_it_untouched(self):
        call = self._drive([b"\x00\x00" * 160] * 10)
        self.assertEqual(
            call.caller_spoke_at, 0.0, "silence was recorded as caller speech"
        )


class _AlwaysSpeech(adapter.audio_utils.Endpointer):
    """Speech whenever the frame is not digital silence.

    Keeps these tests off the Silero model, since what is under test is the
    media loop's bookkeeping rather than the speech decision.
    """

    def is_speech(self, frame: bytes) -> bool:
        return any(frame)


class ACallerIsHeardWhileAReplyIsPreparedTests(unittest.TestCase):
    """A reply in flight with nothing playing must not make the call deaf.

    From a live call on 2026-08-27 at 22:40. The caller asked for a reminder,
    begin_streaming_tts opened the sink at the start of the turn, xAI was
    rate-limited upstream and retried, and for 110 seconds reply_in_flight stayed
    true with no audio ever sent. The caller's speech was routed to barge-in
    detection and dropped, so they could neither hear nor be heard, and hung up.

    The whole-file path never showed this, because it sets ``speaking`` when
    playback begins, after generation. The streaming sink opens at the start of
    the turn, so the window was the whole turn rather than the playback.
    """

    def _drive(self, *, speaking=False, streaming=False, audio_started=False,
               barge_frames=0):
        """Feed one speech-like frame and report where it went."""
        import base64
        import json

        fed, barged, seen = [], [], {}

        class _Endpointer(adapter.audio_utils.Endpointer):
            def is_speech(self, frame: bytes) -> bool:
                return any(frame)

            def feed(self, frame: bytes):
                fed.append(frame)
                return None

        async def go():
            calls: dict = {}
            loud = b"\x40\x10" * 160
            script = [
                json.dumps({"event": "start",
                            "start": {"callId": "cu-1", "streamId": "s1"}}),
            ] + [
                json.dumps({"event": "media", "streamId": "s1",
                            "media": {"payload": base64.b64encode(loud).decode()}})
                for _ in range(8)
            ]
            ws = _ScriptedWS(script)

            def arm(call):
                call.speaking = speaking
                call.streaming = streaming
                call.audio_started = audio_started
                call.barge_frames = barge_frames
                seen["call"] = call
                call.barge_in = lambda: barged.append(True) or asyncio.sleep(0)

            with patch.object(web, "WebSocketResponse", lambda **kw: ws):
                await adapter.run_media_ws(
                    object(),
                    settings=adapter.SessionSettings(),
                    calls=calls,
                    endpointer_factory=lambda: _Endpointer(16000),
                    on_utterance=lambda call, pcm: asyncio.sleep(0),
                    on_call_start=arm,
                )

        asyncio.run(go())
        return fed, barged, seen.get("call")

    def test_a_streaming_reply_with_no_audio_yet_still_feeds_the_endpointer(self):
        fed, _barged, _c = self._drive(streaming=True, audio_started=False)
        self.assertTrue(fed, "the caller's speech was dropped, so the call was deaf")

    def test_a_whole_file_reply_with_no_audio_yet_also_feeds_it(self):
        fed, _barged, _c = self._drive(speaking=True, audio_started=False)
        self.assertTrue(fed, "the caller's speech was dropped, so the call was deaf")

    def test_audio_actually_playing_routes_to_barge_in_instead(self):
        fed, barged, _c = self._drive(streaming=True, audio_started=True)
        self.assertEqual(fed, [], "endpointed speech that was talking over the agent")
        self.assertTrue(barged, "barge-in never fired while audio was playing")

    def test_an_idle_call_feeds_the_endpointer(self):
        fed, barged, _c = self._drive()
        self.assertTrue(fed)
        self.assertEqual(barged, [])

    def test_audio_played_but_no_reply_in_flight_still_feeds_the_endpointer(self):
        """audio_started outlives the reply, so it cannot gate hearing alone.

        begin_turn clears it, which happens when the *next* reply starts. Between
        one reply finishing and the next beginning it stays true, so gating on it
        without also requiring a reply in flight leaves the caller unheard for
        exactly the stretch they are most likely to speak in.
        """
        fed, barged, _c = self._drive(audio_started=True)
        self.assertTrue(fed, "the caller went unheard after a reply had played")
        self.assertEqual(barged, [], "barged with no reply in flight")

    def test_a_stale_barge_counter_is_cleared_while_nothing_plays(self):
        """Frames counted under one reply must not carry into the next.

        barge_frames_needed is 4, so three frames left over from a reply that
        finished would let a single frame of the next one trigger an immediate
        abort.
        """
        _fed, _barged, call = self._drive(barge_frames=3)
        self.assertEqual(call.barge_frames, 0, "a stale barge count survived")


class OpeningAnOutboundCallTests(unittest.IsolatedAsyncioTestCase):
    """Speak first on an outbound leg, but yield to whoever answered.

    The grace period exists because someone who has just picked up usually says
    "hello" themselves. Talking over that is worse than a moment of quiet.
    """

    def _adapter_and_call(self):
        a = _adapter()
        call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]))
        a._calls["c1"] = call
        a._openings = {}
        dispatched = []

        async def _dispatch(c, text):
            dispatched.append(text)

        a._dispatch_to_agent = _dispatch
        return a, call, dispatched

    async def test_it_opens_when_the_answerer_stays_quiet(self):
        a, call, dispatched = self._adapter_and_call()
        with patch.object(adapter, "OPENING_GRACE_SECONDS", 0):
            await a._open_the_conversation(call, "say hello")
        self.assertEqual(dispatched, ["say hello"])

    async def test_it_yields_when_the_answerer_speaks_first(self):
        a, call, dispatched = self._adapter_and_call()
        call.caller_spoke_at = adapter.time.monotonic()
        with patch.object(adapter, "OPENING_GRACE_SECONDS", 0):
            await a._open_the_conversation(call, "say hello")
        self.assertEqual(dispatched, [], "talked over the person who answered")

    async def test_it_does_not_open_a_call_that_has_already_ended(self):
        a, call, dispatched = self._adapter_and_call()
        a._calls.pop("c1")
        with patch.object(adapter, "OPENING_GRACE_SECONDS", 0):
            await a._open_the_conversation(call, "say hello")
        self.assertEqual(dispatched, [])

    async def test_a_replaced_call_on_the_same_id_is_not_opened(self):
        """A reconnect installs a new session; the old one must not speak."""
        a, call, dispatched = self._adapter_and_call()
        a._calls["c1"] = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]))
        with patch.object(adapter, "OPENING_GRACE_SECONDS", 0):
            await a._open_the_conversation(call, "say hello")
        self.assertEqual(dispatched, [])

    def test_the_start_frame_schedules_an_owed_opening(self):
        a, call, _dispatched = self._adapter_and_call()
        a._openings["c1"] = "say hello"
        spawned = []
        call.spawn = lambda coro: spawned.append(coro) or coro.close()
        a._call_watchdog = lambda c: _noop_coro()
        a._on_call_start(call)
        self.assertEqual(len(spawned), 2, "watchdog and opening should both spawn")
        self.assertEqual(a._openings, {}, "the opening must not be owed twice")

    def test_an_inbound_call_is_owed_no_opening(self):
        a, call, _dispatched = self._adapter_and_call()
        spawned = []
        call.spawn = lambda coro: spawned.append(coro) or coro.close()
        a._call_watchdog = lambda c: _noop_coro()
        a._on_call_start(call)
        self.assertEqual(len(spawned), 1, "only the watchdog belongs on an inbound leg")


def _noop_coro():
    async def _c():
        return None
    return _c()
