"""Call-termination behavior: the marker must affect only the call it belongs to."""

import unittest
from unittest.mock import patch

from hermes_plivo_voice import adapter, audio_utils


class _Cfg:
    """Minimal stand-in for the platform config the adapter is constructed with."""

    enabled = True
    token = ""
    api_key = ""

    def __init__(self) -> None:
        self.extra: dict = {}


def _adapter():
    with patch.object(adapter, "Platform", lambda _n: "plivo_voice"), \
         patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None):
        a = adapter.PlivoVoiceAdapter.__new__(adapter.PlivoVoiceAdapter)
        a._calls = {}
        a._settings = adapter.SessionSettings()
        return a


def _call(chat_id):
    return adapter.CallSession(chat_id=chat_id, ws=None)


class EndCallTests(unittest.IsolatedAsyncioTestCase):
    async def test_marker_ends_only_the_call_it_arrived_on(self):
        a = _adapter()
        first, second = _call("call-1"), _call("call-2")
        a._calls = {"call-1": first, "call-2": second}
        await a.send("call-1", f"Goodbye. {adapter.END_CALL_MARKER}")
        self.assertTrue(first.end_after_reply)
        self.assertFalse(second.end_after_reply, "another live call must not be ended")

    async def test_reply_without_the_marker_leaves_the_call_open(self):
        a = _adapter()
        call = _call("call-1")
        a._calls = {"call-1": call}
        await a.send("call-1", "Here is the answer you asked for.")
        self.assertFalse(call.end_after_reply)

    def test_marker_is_stripped_before_the_reply_is_spoken(self):
        a = _adapter()
        with patch.object(adapter.BasePlatformAdapter, "prepare_tts_text", lambda self, t: t):
            spoken = a.prepare_tts_text(f"That is all. {adapter.END_CALL_MARKER}")
        self.assertNotIn(adapter.END_CALL_MARKER, spoken)
        self.assertIn("That is all.", spoken)

    def test_the_default_prompt_tells_the_agent_how_to_end_a_call(self):
        self.assertIn(adapter.END_CALL_MARKER, adapter.DEFAULT_VOICE_PROMPT)


if __name__ == "__main__":
    unittest.main()


class _EnergyEndpointer(audio_utils.Endpointer):
    """A loudness detector, for exercising the base class timing logic only.

    Production has no energy path: `make_endpointer` returns Silero or raises,
    because a threshold reads room noise as speech. The buffering, silence and
    minimum-speech rules still need testing without loading a model, so this
    supplies the one method the base class leaves abstract.
    """

    def __init__(self, sample_rate, *, threshold=500, **kwargs):
        super().__init__(sample_rate, **kwargs)
        self.threshold = threshold

    def is_speech(self, frame: bytes) -> bool:
        import audioop

        if not frame:
            return False
        return audioop.rms(frame, audio_utils.PCM_SAMPLE_WIDTH) >= self.threshold


class ActivityTrackingTests(unittest.TestCase):
    """The idle watchdog must measure from the last caller activity.

    A live call was ended exactly at the idle timeout measured from the start of
    the call, because speech never refreshed the activity stamp. These tests pin
    the pieces that failure depended on.
    """

    def test_endpointer_reports_being_mid_utterance(self):
        ep = _EnergyEndpointer(16000, threshold=100, silence_ms=400)
        self.assertFalse(ep.in_speech)
        loud = (b"\x00\x20" * 320)  # one 20 ms frame above the threshold
        ep.feed(loud)
        self.assertTrue(ep.in_speech, "speech must be visible while the turn is open")
        for _ in range(40):
            ep.feed(b"\x00\x00" * 320)
        self.assertFalse(ep.in_speech, "the turn must close after trailing silence")

    def test_media_loop_refreshes_activity_on_speech(self):
        import inspect

        from hermes_plivo_voice import adapter

        src = inspect.getsource(adapter.run_media_ws)
        self.assertIn("call.endpointer.in_speech", src)
        self.assertIn("call.last_activity = time.monotonic()", src)


class LateTranscriptTests(unittest.IsolatedAsyncioTestCase):
    """Speech recognition runs on a thread that cannot be interrupted, so a
    result can arrive after the caller has hung up. It must not start a turn."""

    async def test_transcript_for_an_ended_call_is_discarded(self):
        a = _adapter()
        call = _call("gone-call")
        call.endpointer = type("E", (), {"last_speech_ratio": 1.0})()
        a._calls = {}  # the call has already been torn down
        dispatched = []
        a._dispatch_to_agent = lambda c, t: dispatched.append(t)
        a._transcribe = lambda pcm: "text arriving too late"
        await a._transcribe_and_dispatch(call, b"\x00\x00" * 100)
        self.assertEqual(dispatched, [], "a turn must not start for a call that ended")

    async def test_mostly_silent_clip_never_reaches_speech_recognition(self):
        a = _adapter()
        call = _call("noise-call")
        call.endpointer = type("E", (), {"last_speech_ratio": 0.05})()
        a._calls = {"noise-call": call}
        called = []
        a._transcribe = lambda pcm: called.append(1) or "invented sentence"
        await a._transcribe_and_dispatch(call, b"\x00\x00" * 100)
        self.assertEqual(called, [], "a mostly-silent clip must be dropped before recognition")


class EndCallYieldsToASpeakingCallerTests(unittest.IsolatedAsyncioTestCase):
    """The agent's decision to finish is stale the moment the caller talks again.

    From a live call on 2026-08-27 at 14:34. The reply carried the end marker,
    the plugin waited 3.3s for Plivo to confirm playback, and the caller spoke
    during that wait. The heartbeat recorded in_speech=True at 0.95 speech
    probability, 6.4 seconds of their speech was endpointed one second before
    the hangup, and the line was cut anyway.

    Barge-in cannot cover this window, because it only runs while a reply is
    playing and this is the wait after playback was handed over.
    """

    def _armed(self):
        a = _adapter()
        call = _call("c1")
        call.end_after_reply = True
        a._calls["c1"] = call
        hung: list = []

        async def _hangup(chat_id, reason=""):
            hung.append(reason)
            return True

        async def _acked(_timeout):
            return True

        a.hangup = _hangup
        call.await_playback = _acked
        return a, call, hung

    async def test_a_caller_mid_utterance_keeps_the_call(self):
        a, call, hung = self._armed()

        class _Talking:
            in_speech = True

        call.endpointer = _Talking()
        await a._finish_call_if_requested(call, interrupted=False)
        self.assertEqual(hung, [], "hung up on a caller who was mid-sentence")
        self.assertFalse(call.end_after_reply, "a cancelled end must not fire later")

    async def test_speech_during_the_playback_wait_keeps_the_call(self):
        """The exact live sequence: the utterance completes inside the ack wait."""
        a, call, hung = self._armed()

        class _Idle:
            in_speech = False

        call.endpointer = _Idle()

        async def _acked_then_speech(_timeout):
            # Endpointed during the wait, so in_speech is already back to False.
            call.caller_spoke_at = adapter.time.monotonic()
            return True

        call.await_playback = _acked_then_speech
        await a._finish_call_if_requested(call, interrupted=False)
        self.assertEqual(hung, [], "hung up although the caller spoke during the wait")

    async def test_a_silent_caller_still_gets_the_call_ended(self):
        a, call, hung = self._armed()

        class _Idle:
            in_speech = False

        call.endpointer = _Idle()
        call.caller_spoke_at = adapter.time.monotonic() - 60
        await a._finish_call_if_requested(call, interrupted=False)
        self.assertEqual(len(hung), 1, "a finished conversation must still hang up")

    async def test_a_session_without_an_endpointer_does_not_crash(self):
        """The optional endpointer once made this path raise AttributeError."""
        a, call, hung = self._armed()
        call.endpointer = None
        call.caller_spoke_at = adapter.time.monotonic() - 60
        await a._finish_call_if_requested(call, interrupted=False)
        self.assertEqual(len(hung), 1)


class CallerSpeechIsTrackedSeparatelyTests(unittest.TestCase):
    """caller_spoke_at must mean the caller, never a reply finishing.

    last_activity is also bumped when a reply finishes playing, to stop a long
    reply tripping the idle watchdog. Reusing it for end-of-call would have made
    every completed reply look like the caller talking.
    """

    def test_a_finished_reply_does_not_look_like_caller_speech(self):
        call = _call("c1")
        self.assertEqual(call.caller_spoke_at, 0.0)
        # What send_voice does in its finally block.
        call.last_activity = adapter.time.monotonic()
        self.assertEqual(
            call.caller_spoke_at, 0.0,
            "a reply finishing was recorded as the caller speaking",
        )
        self.assertFalse(call.caller_speaking_since(0.0) if call.endpointer else False)

    def test_caller_speech_advances_it(self):
        call = _call("c1")
        mark = adapter.time.monotonic()
        call.caller_spoke_at = adapter.time.monotonic()
        self.assertTrue(call.caller_speaking_since(mark))
