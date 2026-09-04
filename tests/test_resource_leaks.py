"""Tests for resources the plugin must release on every exit path.

Each of these leaks only on an abnormal path, a cancellation, a reconnect or a
malformed frame, which is exactly where the happy-path tests do not look. A
leak here is unbounded over the lifetime of a long-running gateway.
"""

import asyncio
import struct
import unittest
from unittest.mock import patch

from aiohttp import web

from hermes_plivo_voice import adapter


class _Cfg:
    enabled = True
    token = ""
    api_key = ""

    def __init__(self) -> None:
        self.extra: dict = {}


class _FakeProc:
    """A subprocess that never finishes, so cancellation is the only way out."""

    def __init__(self) -> None:
        self.returncode = None
        self.killed = False
        self.waited = False

    async def communicate(self):
        await asyncio.sleep(3600)
        return b"", b""

    def kill(self) -> None:
        self.killed = True
        self.returncode = -9

    async def wait(self) -> int:
        self.waited = True
        return -9


class FfmpegCancellationTests(unittest.TestCase):
    """A barge-in cancels the task decoding the reply.

    asyncio does not kill a child process when the task awaiting it is
    cancelled, so without an explicit kill every interrupted reply on the
    non-streaming path leaves an ffmpeg behind holding a pipe nobody reads.
    """

    def test_a_cancelled_decode_kills_the_child(self):
        proc = _FakeProc()

        async def fake_exec(*args, **kwargs):
            return proc

        async def go():
            with (
                patch.object(adapter.shutil, "which", lambda _: "/usr/bin/ffmpeg"),
                patch.object(adapter.asyncio, "create_subprocess_exec", fake_exec),
            ):
                task = asyncio.create_task(adapter.decode_to_pcm8k("reply.mp3"))
                await asyncio.sleep(0.05)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task

        asyncio.run(go())
        self.assertTrue(proc.killed, "ffmpeg was left running after cancellation")

    def test_a_successful_decode_is_not_killed(self):
        class _Ok(_FakeProc):
            async def communicate(self):
                self.returncode = 0
                return b"pcm", b""

        proc = _Ok()

        async def fake_exec(*args, **kwargs):
            return proc

        async def go():
            with (
                patch.object(adapter.shutil, "which", lambda _: "/usr/bin/ffmpeg"),
                patch.object(adapter.asyncio, "create_subprocess_exec", fake_exec),
            ):
                self.assertEqual(await adapter.decode_to_pcm8k("reply.mp3"), b"pcm")

        asyncio.run(go())
        self.assertFalse(proc.killed)


class _ScriptedWS:
    """Stands in for the media WebSocket, replaying a fixed list of frames."""

    ws_protocol = "audio.drachtio.org"

    def __init__(self, frames, on_exhausted=None):
        self._frames = list(frames)
        self._on_exhausted = on_exhausted
        self.sent: list = []
        self.closed = False

    async def prepare(self, request):
        return None

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._frames:
            if self._on_exhausted is not None:
                self._on_exhausted()
                self._on_exhausted = None
            raise StopAsyncIteration
        payload = self._frames.pop(0)
        return type("Msg", (), {"type": web.WSMsgType.TEXT, "data": payload})()

    async def send_str(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


def _start_frame(call_id="cu-1", stream_id="s1"):
    import json

    return json.dumps(
        {"event": "start", "start": {"callId": call_id, "streamId": stream_id}}
    )


async def _drive(frames, *, calls, on_call_end=None, on_stream_lost=None,
                 on_exhausted=None, raw_dump_path=""):
    ws = _ScriptedWS(frames, on_exhausted=on_exhausted)
    with patch.object(web, "WebSocketResponse", lambda **kw: ws):
        await adapter.run_media_ws(
            object(),
            settings=adapter.SessionSettings(raw_dump_path=raw_dump_path),
            calls=calls,
            endpointer_factory=lambda: adapter.audio_utils.make_endpointer(16000),
            on_utterance=lambda call, pcm: asyncio.sleep(0),
            on_call_end=on_call_end,
            on_stream_lost=on_stream_lost,
        )
    return ws


class StaleTeardownTests(unittest.TestCase):
    """A reconnect under keepCallAlive puts two sockets on one call.

    The older socket's teardown must release only what it owns. Reaching into
    the registry entry a newer socket now holds would strip the live call of the
    caller's number and schedule a reap against it.
    """

    def test_a_stale_socket_does_not_run_the_live_calls_teardown(self):
        calls: dict = {}
        ended: list = []
        lost: list = []

        def hijack():
            # A newer socket registers the same chat id, as a reconnect would.
            calls["cu-1"] = adapter.CallSession(chat_id="cu-1", ws=None, stream_id="s2")

        asyncio.run(
            _drive(
                [_start_frame()],
                calls=calls,
                on_call_end=ended.append,
                on_stream_lost=lost.append,
                on_exhausted=hijack,
            )
        )
        self.assertEqual(ended, [], "the stale teardown dropped the live call's number")
        self.assertEqual(lost, [], "the stale teardown scheduled a reap on a live call")
        self.assertEqual(calls["cu-1"].stream_id, "s2", "the live session was evicted")

    def test_a_socket_that_still_owns_the_call_does_run_teardown(self):
        calls: dict = {}
        ended: list = []
        lost: list = []
        asyncio.run(
            _drive(
                [_start_frame()],
                calls=calls,
                on_call_end=ended.append,
                on_stream_lost=lost.append,
            )
        )
        self.assertEqual(ended, ["cu-1"])
        self.assertEqual(lost, ["cu-1"], "a socket lost without a stop frame must reap")
        self.assertNotIn("cu-1", calls)


class DuplicateStartFrameTests(unittest.TestCase):
    """One socket carries one call.

    A second start frame used to replace the session object. Only the frame in
    scope at teardown gets its dump handle closed and its tasks cancelled, so
    the replaced session was stranded.
    """

    def test_a_second_start_frame_is_ignored(self):
        calls: dict = {}
        asyncio.run(
            _drive(
                [_start_frame("cu-1", "s1"), _start_frame("cu-2", "s2")],
                calls=calls,
            )
        )
        self.assertNotIn("cu-2", calls, "a second start frame created a second session")

    def test_the_first_session_stays_the_one_torn_down(self):
        calls: dict = {}
        ended: list = []
        asyncio.run(
            _drive(
                [_start_frame("cu-1", "s1"), _start_frame("cu-2", "s2")],
                calls=calls,
                on_call_end=ended.append,
            )
        )
        self.assertEqual(ended, ["cu-1"])


class TeardownCompletesCancellationsTests(unittest.TestCase):
    """Cancelling a task is not the same as it having stopped.

    A task cancelled and abandoned runs its cleanup whenever the loop next
    reaches it, which on shutdown can be never. Anything the task held in an
    ``async with``, such as the HTTP session that writes to Plivo, is then
    stranded open.
    """

    def _adapter(self):
        with (
            patch.object(adapter, "Platform", lambda n: n),
            patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
        ):
            a = adapter.PlivoVoiceAdapter(_Cfg())
        a._calls = {}
        a._reap_tasks = set()
        a._stream_tokens = {}
        a._callers = {}
        a._tunnel = None
        a._runner = None
        return a

    def test_a_provisioning_task_finishes_its_cleanup_before_disconnect_returns(self):
        released = []

        async def go():
            a = self._adapter()

            async def wiring():
                try:
                    await asyncio.sleep(3600)
                finally:
                    released.append("wire")

            a._wire_task = asyncio.create_task(wiring())
            a._warmup_task = None
            await asyncio.sleep(0.05)
            await a.disconnect()
            self.assertEqual(
                released, ["wire"], "disconnect() returned with cleanup still pending"
            )

        asyncio.run(go())

    def test_a_per_call_task_also_finishes_before_disconnect_returns(self):
        released = []

        async def go():
            a = self._adapter()
            call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]), stream_id="s1")
            a._calls["c1"] = call

            async def work():
                try:
                    await asyncio.sleep(3600)
                finally:
                    released.append("call")

            call.spawn(work())
            a._wire_task = None
            a._warmup_task = None
            await asyncio.sleep(0.05)
            await a.disconnect()
            self.assertEqual(released, ["call"])

        asyncio.run(go())


class WatchdogSurvivalTests(unittest.TestCase):
    """The watchdog is the only thing enforcing either call limit.

    keepCallAlive keeps the Plivo leg up on purpose, so a watchdog that dies on
    a transient API failure leaves the call running with no idle timeout and no
    length cap at all.
    """

    def _adapter(self, *, idle=0.0, cap=0.0):
        with (
            patch.object(adapter, "Platform", lambda n: n),
            patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
        ):
            a = adapter.PlivoVoiceAdapter(_Cfg())
        a._calls = {}
        a._settings = adapter.SessionSettings(idle_timeout=idle, max_call_seconds=cap)
        return a

    def test_a_failing_hangup_does_not_end_the_watchdog(self):
        attempts = []

        async def go():
            a = self._adapter(cap=0.01)
            call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]), stream_id="s1")
            call.started_at = call.last_activity = adapter.time.monotonic() - 100
            a._calls["c1"] = call

            async def flaky(chat_id, reason=""):
                attempts.append(reason)
                if len(attempts) < 3:
                    raise RuntimeError("plivo api unavailable")
                return True

            real_sleep = asyncio.sleep  # patching the module would recurse
            with (
                patch.object(a, "hangup", flaky),
                patch.object(adapter.asyncio, "sleep", lambda _: real_sleep(0)),
            ):
                task = asyncio.create_task(a._call_watchdog(call))
                await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(go())
        self.assertGreaterEqual(
            len(attempts), 3, "the watchdog stopped retrying after a failed hangup"
        )

    def test_a_hangup_that_fails_without_raising_does_not_end_the_watchdog(self):
        """The failure mode that actually happens, and was the one not covered.

        setup.hangup_call catches every exception and returns False, so a Plivo
        outage or a 500 reaches the watchdog as a falsy return rather than as a
        raise. The loop used to return unconditionally after calling hangup, and
        only the exception path kept it alive, so the common failure left the
        call running with no idle timeout and no length cap.
        """
        attempts = []

        async def go():
            a = self._adapter(cap=0.01)
            call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]), stream_id="s1")
            call.started_at = call.last_activity = adapter.time.monotonic() - 100
            a._calls["c1"] = call

            async def refuses(chat_id, reason=""):
                attempts.append(reason)
                return len(attempts) >= 3

            real_sleep = asyncio.sleep  # patching the module would recurse
            with (
                patch.object(a, "hangup", refuses),
                patch.object(adapter.asyncio, "sleep", lambda _: real_sleep(0)),
            ):
                task = asyncio.create_task(a._call_watchdog(call))
                await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(go())
        self.assertGreaterEqual(
            len(attempts), 3, "the watchdog gave up after a hangup returned False"
        )

    def test_the_watchdog_stops_once_the_call_is_gone_even_if_hangup_never_works(self):
        """Retrying must not become an endless loop on a call that has ended."""
        attempts = []

        async def go():
            a = self._adapter(cap=0.01)
            call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]), stream_id="s1")
            call.started_at = call.last_activity = adapter.time.monotonic() - 100
            a._calls["c1"] = call

            async def never_works(chat_id, reason=""):
                attempts.append(reason)
                if len(attempts) == 2:
                    a._calls.pop("c1", None)  # the reap path got there first
                return False

            real_sleep = asyncio.sleep
            with (
                patch.object(a, "hangup", never_works),
                patch.object(adapter.asyncio, "sleep", lambda _: real_sleep(0)),
            ):
                task = asyncio.create_task(a._call_watchdog(call))
                await asyncio.wait_for(task, timeout=2.0)

        asyncio.run(go())
        self.assertEqual(len(attempts), 2, "the watchdog kept retrying a call that had ended")

    def test_a_spawned_task_that_raises_is_logged(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]), stream_id="s1")

            async def boom():
                raise RuntimeError("turn exploded")

            with self.assertLogs("hermes_plivo_voice.adapter", level="ERROR") as caught:
                call.spawn(boom())
                await asyncio.sleep(0.05)
            self.assertTrue(
                any("turn exploded" in line for line in caught.output),
                "a spawned task failed without leaving any record",
            )

        asyncio.run(go())

    def test_a_cancelled_task_is_not_reported_as_a_failure(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_ScriptedWS([]), stream_id="s1")

            async def sleeper():
                await asyncio.sleep(3600)

            call.spawn(sleeper())
            await asyncio.sleep(0.01)
            call.cancel_tasks()
            await asyncio.sleep(0.05)

        asyncio.run(go())


class _AlwaysSpeech:
    """Endpointer stub that calls every frame speech and never endpoints."""

    model_based = True
    in_speech = False

    def is_speech(self, frame: bytes) -> bool:
        return True

    def feed(self, frame: bytes):
        return None

    def reset(self) -> None:
        pass


def _media_frame(pcm: bytes, seq: int = 2, sid: str = "s1") -> str:
    import base64
    import json

    return json.dumps({
        "event": "media",
        "sequenceNumber": seq,
        "streamId": sid,
        "media": {"track": "inbound", "payload": base64.b64encode(pcm).decode()},
    })


class BargeInRequiresAudibleAudioTests(unittest.TestCase):
    """A caller cannot interrupt a reply they have not begun to hear.

    begin_streaming_tts marks the call as streaming when the sink opens, but the
    first chunk of audio can arrive seconds later. Treating speech in that gap
    as barge-in set handle.aborted, and the consumer then returned before
    synthesising anything, so the caller heard nothing at all and no error was
    logged. Measured live at 3 ms between the sink opening and a spurious
    barge-in.
    """

    def _drive(self, *, audio_started):
        """Feed loud frames while a reply is pending. Returns barge_in calls."""
        calls: dict = {}
        barged: list = []

        async def go():
            loud = b"\x00\x40" * 160
            frames = [_start_frame("cu-1", "s1")] + [_media_frame(loud, i) for i in range(2, 40)]
            ws = _ScriptedWS(frames)

            def arm(call):
                call.endpointer = _AlwaysSpeech()
                call.streaming = True
                call.audio_started = audio_started

                async def _record():
                    barged.append(call.chat_id)
                call.barge_in = _record

            with patch.object(web, "WebSocketResponse", lambda **kw: ws):
                await adapter.run_media_ws(
                    object(),
                    settings=adapter.SessionSettings(),
                    calls=calls,
                    endpointer_factory=_AlwaysSpeech,
                    on_utterance=lambda call, pcm: asyncio.sleep(0),
                    on_call_start=arm,
                )

        asyncio.run(go())
        return barged

    def test_speech_before_any_audio_does_not_barge(self):
        self.assertEqual(
            self._drive(audio_started=False),
            [],
            "aborted a reply the caller had not started hearing",
        )

    def test_speech_after_audio_started_does_barge(self):
        self.assertTrue(
            self._drive(audio_started=True),
            "a caller talking over audible audio must interrupt it",
        )

    def test_a_turn_starts_with_audio_not_yet_started(self):
        call = adapter.CallSession(chat_id="c1", ws=None, stream_id="s1")
        call.audio_started = True
        call.begin_turn()
        self.assertFalse(call.audio_started)


class _RecordsWhatItSees:
    """Endpointer stub that records the peak amplitude handed to is_speech."""

    model_based = True
    in_speech = False

    def __init__(self) -> None:
        self.peaks: list = []

    def is_speech(self, frame: bytes) -> bool:
        self.peaks.append(max(abs(v) for v in struct.unpack(f"<{len(frame)//2}h", frame)) if frame else 0)
        return False

    def feed(self, frame: bytes):
        return None

    def reset(self) -> None:
        pass


class BargeInSeesNormalisedAudioTests(unittest.TestCase):
    """The barge-in check and the transcriber must read the same level.

    normalize_peak was applied only to the endpointed utterance on its way to
    speech-to-text, so on a quiet line Silero returned about 0.00 for frames it
    later transcribed correctly, and barge-in never fired on a real call.
    """

    def test_the_frame_handed_to_is_speech_is_lifted(self):
        probe = _RecordsWhatItSees()
        calls: dict = {}

        async def go():
            quiet = b"\xd0\x01" * 160  # peak 464, about 1.4 percent of full scale
            frames = [_start_frame("cu-1", "s1")] + [_media_frame(quiet, i) for i in range(2, 12)]
            ws = _ScriptedWS(frames)

            def arm(call):
                call.endpointer = probe
                call.streaming = True
                call.audio_started = True
                call.barge_in = lambda: asyncio.sleep(0)

            with patch.object(web, "WebSocketResponse", lambda **kw: ws):
                await adapter.run_media_ws(
                    object(),
                    settings=adapter.SessionSettings(),
                    calls=calls,
                    endpointer_factory=_RecordsWhatItSees,
                    on_utterance=lambda call, pcm: asyncio.sleep(0),
                    on_call_start=arm,
                )

        asyncio.run(go())
        self.assertTrue(probe.peaks, "is_speech was never reached")
        self.assertGreater(
            max(probe.peaks), 4000,
            "the barge-in check received the raw quiet frame instead of a normalised one",
        )
