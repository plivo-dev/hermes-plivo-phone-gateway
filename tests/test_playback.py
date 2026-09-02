"""Tests that a reply the caller never heard is not reported as delivered.

Both playback paths write to the media WebSocket. A failed write means part of
the answer, or all of it, never reached the caller, so it cannot be logged at
debug and answered with success: the gateway would move on, and on the
whole-file path the end-of-call marker would then hang up on a caller who was
never told anything.
"""

import asyncio
import os
import unittest
from unittest.mock import patch

from hermes_plivo_voice import adapter

REPLY_8K = b"\x01\x02" * (adapter.FRAME_BYTES_8K // 2 * 3)  # three frames' worth


class _WS:
    """A media socket that can be made to fail on a chosen write."""

    def __init__(self, fail_after=None):
        self.sent: list = []
        self.fail_after = fail_after
        self.closed = False

    async def send_str(self, data: str) -> None:
        if self.fail_after is not None and len(self.sent) >= self.fail_after:
            raise ConnectionResetError("the media socket is gone")
        self.sent.append(data)

    async def close(self) -> None:
        self.closed = True


class _Passthrough:
    """Stands in for the outbound resampler; the rates are not what is tested."""

    def convert(self, pcm: bytes) -> bytes:
        return pcm


def _adapter():
    with (
        patch.object(adapter, "Platform", lambda n: n),
        patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
    ):
        a = adapter.PlivoVoiceAdapter(object())
    a._calls = {}
    return a


def _session(a, ws, chat_id="c1"):
    call = adapter.CallSession(chat_id=chat_id, ws=ws, stream_id="s1")
    call.started_at = call.last_activity = 0.0
    a._calls[chat_id] = call
    return call


async def _decoded(path):
    return REPLY_8K


class WholeFilePlaybackTests(unittest.TestCase):
    def test_a_failed_frame_raises_rather_than_ending_the_loop_quietly(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_WS(fail_after=1), stream_id="s1")
            with self.assertRaises(adapter.PlaybackFailed) as raised:
                await call.play_pcm8k(REPLY_8K)
            self.assertIn("after 1 frames", str(raised.exception))

        asyncio.run(go())

    def test_a_complete_playback_reports_the_frames_it_sent(self):
        async def go():
            call = adapter.CallSession(chat_id="c1", ws=_WS(), stream_id="s1")
            with patch.object(adapter, "FRAME_SECS", 0.0):
                frames, interrupted = await call.play_pcm8k(REPLY_8K)
            self.assertEqual(frames, 3)
            self.assertFalse(interrupted)

        asyncio.run(go())

    def test_send_voice_reports_a_failed_reply_as_a_failure(self):
        async def go():
            a = _adapter()
            _session(a, _WS(fail_after=1))
            with patch.object(adapter, "decode_to_pcm8k", _decoded):
                result = await a.send_voice("c1", "/tmp/reply.mp3")
            self.assertFalse(result.success, "a reply the caller never heard reported success")
            self.assertTrue(result.error)

        asyncio.run(go())

    def test_send_voice_reports_a_delivered_reply_as_a_success(self):
        async def go():
            a = _adapter()
            _session(a, _WS())
            with (
                patch.object(adapter, "decode_to_pcm8k", _decoded),
                patch.object(adapter, "FRAME_SECS", 0.0),
            ):
                result = await a.send_voice("c1", "/tmp/reply.mp3")
            self.assertTrue(result.success)

        asyncio.run(go())

    def test_a_failed_reply_neither_waits_for_an_ack_nor_hangs_up(self):
        """The end-of-call marker must not fire on a goodbye nobody heard, and
        waiting for Plivo to acknowledge playback is pointless once the socket
        has gone: it only spends the timeout."""
        async def go():
            a = _adapter()
            ws = _WS()
            call = _session(a, ws)
            acked, ended = [], []

            async def _fail_and_request_the_end(data):
                # The agent's turn asked to end the call while this reply was
                # still going out, which is the ordering the marker can produce.
                call.end_after_reply = True
                raise ConnectionResetError("the media socket is gone")

            ws.send_str = _fail_and_request_the_end

            async def _await_playback(self, timeout):
                acked.append(timeout)
                return True

            async def _hangup(chat_id, reason=""):
                ended.append(chat_id)
                return True

            with (
                patch.object(adapter, "decode_to_pcm8k", _decoded),
                patch.object(adapter.CallSession, "await_playback", _await_playback),
                patch.object(a, "hangup", _hangup),
            ):
                result = await a.send_voice("c1", "/tmp/reply.mp3")
            self.assertFalse(result.success)
            self.assertEqual(ended, [], "hung up on a caller who heard nothing")
            self.assertEqual(acked, [], "waited for an acknowledgement of nothing")

        asyncio.run(go())

    def test_the_playback_state_is_cleared_even_when_playback_failed(self):
        async def go():
            a = _adapter()
            call = _session(a, _WS(fail_after=1))
            with patch.object(adapter, "decode_to_pcm8k", _decoded):
                await a.send_voice("c1", "/tmp/reply.mp3")
            self.assertFalse(call.speaking, "the call is stuck being spoken to")

        asyncio.run(go())


class StreamingPlaybackTests(unittest.TestCase):
    def _handle(self, a, ws):
        call = _session(a, ws)
        call.out_resampler = _Passthrough()
        call.streaming = True
        call.handle = adapter.StreamingTTSHandle(chat_id="c1")
        return call, call.handle

    def test_a_failed_chunk_raises_so_the_gateway_aborts_the_reply(self):
        async def go():
            a = _adapter()
            call, handle = self._handle(a, _WS(fail_after=0))
            with self.assertRaises(adapter.PlaybackFailed):
                await a.write_streaming_tts(handle, b"\x01\x02" * 160)
            self.assertFalse(handle.audible, "a chunk that never arrived was marked audible")
            self.assertFalse(call.streaming, "the call is still marked as streaming")

        asyncio.run(go())

    def test_a_delivered_chunk_marks_the_reply_audible(self):
        async def go():
            a = _adapter()
            _call, handle = self._handle(a, _WS())
            await a.write_streaming_tts(handle, b"\x01\x02" * 160)
            self.assertTrue(handle.audible)

        asyncio.run(go())

    def test_a_chunk_for_a_call_that_has_ended_is_dropped_silently(self):
        """Not a failure: the session is already gone, so there is no reply."""
        async def go():
            a = _adapter()
            handle = adapter.StreamingTTSHandle(chat_id="gone")
            await a.write_streaming_tts(handle, b"\x01\x02" * 160)

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()


class PlaybackAckBudgetTests(unittest.TestCase):
    """The ack wait must be bounded by the audio the caller is still owed.

    Plivo acks a checkpoint with ``playedStream``. When that ack does not arrive,
    everything gated on it pays the timeout, and because the only thing gated on
    it is the hangup after the last reply, the caller hears that timeout as dead
    air. A flat ceiling spends twenty seconds of it to protect one second of
    audio, so the wait is capped by what was handed over but cannot have played.
    """

    def test_nothing_is_owed_before_any_audio_goes_out(self):
        a = _adapter()
        call = _session(a, _WS())
        self.assertEqual(call.playback.owed(), 0.0)

    def test_an_unpaced_burst_owes_almost_the_whole_reply(self):
        """The streaming path sends as fast as the provider produces audio."""
        a = _adapter()
        call = _session(a, _WS())
        call.playback.note_sent(8000 * 2 * 10)  # ten seconds at 8 kHz mono s16
        self.assertGreater(call.playback.owed(), 9.0)

    def test_audio_already_played_is_not_owed_again(self):
        a = _adapter()
        call = _session(a, _WS())
        call.playback.note_sent(8000 * 2 * 1)  # one second
        call.playback.epoch = adapter.time.monotonic() - 30
        self.assertEqual(call.playback.owed(), 0.0)

    def test_a_missing_ack_costs_the_owed_audio_not_the_ceiling(self):
        async def go():
            a = _adapter()
            call = _session(a, _WS())
            call.stream_id = "s1"
            call.playback.note_sent(8000 * 2 * 1)  # one second outstanding
            started = adapter.time.monotonic()
            acked = await call.await_playback(adapter.PLAYBACK_ACK_TIMEOUT)
            elapsed = adapter.time.monotonic() - started
            self.assertFalse(acked)
            self.assertLess(
                elapsed,
                adapter.PLAYBACK_ACK_TIMEOUT / 2,
                f"waited {elapsed:.1f}s of dead air for 1s of audio",
            )
        asyncio.run(go())

    def test_an_arriving_ack_still_returns_at_once(self):
        async def go():
            a = _adapter()
            call = _session(a, _WS())
            call.stream_id = "s1"
            call.playback.note_sent(8000 * 2 * 10)

            async def ack():
                await asyncio.sleep(0.05)
                call.playback.note_acked(call.playback.mark)

            asyncio.get_running_loop().create_task(ack())
            started = adapter.time.monotonic()
            self.assertTrue(await call.await_playback(adapter.PLAYBACK_ACK_TIMEOUT))
            self.assertLess(adapter.time.monotonic() - started, 2.0)
        asyncio.run(go())

    def test_each_turn_starts_the_accounting_over(self):
        a = _adapter()
        call = _session(a, _WS())
        call.playback.note_sent(8000 * 2 * 10)
        call.playback.reset()
        self.assertEqual(call.playback.owed(), 0.0)


class StreamingOptInTests(unittest.TestCase):
    """Taking the reply as chunks is opt-in, because that path does not deliver.

    The gateway's streaming consumer opens the sink and then writes nothing, on
    every provider tried, including on turns that complete. Declining it at
    supports_streaming_tts makes the consumer bail before opening the sink and
    without suppressing the whole-file path, which is how every other Hermes
    platform receives a reply.
    """

    def _adapter_with(self, value):
        with patch.dict(os.environ, {"PLIVO_VOICE_STREAMING_TTS": value}, clear=False):
            return _adapter()

    def test_streaming_is_declined_by_default(self):
        a = self._adapter_with("")
        call = _session(a, _WS())
        self.assertFalse(
            a.supports_streaming_tts(call.chat_id, adapter.AudioFormat(sample_rate=24000))
        )

    def test_streaming_can_be_opted_into(self):
        a = self._adapter_with("true")
        call = _session(a, _WS())
        self.assertTrue(
            a.supports_streaming_tts(call.chat_id, adapter.AudioFormat(sample_rate=24000))
        )

    def test_an_unknown_call_is_declined_even_when_opted_in(self):
        a = self._adapter_with("true")
        self.assertFalse(
            a.supports_streaming_tts("no-such-call", adapter.AudioFormat(sample_rate=24000))
        )

    def test_the_whole_file_sink_still_delivers_when_streaming_is_off(self):
        """send_voice is the only delivery path by default, so it must play."""
        async def go():
            a = self._adapter_with("")
            ws = _WS()
            call = _session(a, ws)
            with patch.object(adapter, "decode_to_pcm8k", _decoded):
                result = await a.send_voice(call.chat_id, "/tmp/reply.mp3")
            self.assertTrue(result.success)
            played = [d for d in ws.sent if "playAudio" in d]
            self.assertTrue(played, "no audio frame reached the socket")
        asyncio.run(go())


class AudioStartedIsAFactTests(unittest.TestCase):
    """audio_started gates barge-in, so it must mean a frame really went out.

    Set before the send loop, a reply interrupted at frame zero still claimed
    audio had started, which would let the next caller utterance interrupt
    something never heard. The streaming path already set it after a successful
    send; this makes the whole-file path agree.
    """

    def test_a_reply_interrupted_at_frame_zero_never_started(self):
        async def go():
            a = _adapter()
            call = _session(a, _WS())
            call.interrupt = True  # barge-in landed before playback began
            frames, interrupted = await call.play_pcm8k(b"\x00\x01" * 8000)
            self.assertEqual(frames, 0)
            self.assertTrue(interrupted)
            self.assertFalse(call.audio_started, "claimed audio started with 0 frames sent")
        asyncio.run(go())

    def test_a_reply_that_sends_a_frame_did_start(self):
        async def go():
            a = _adapter()
            call = _session(a, _WS())
            frames, _ = await call.play_pcm8k(b"\x00\x01" * 8000)
            self.assertGreater(frames, 0)
            self.assertTrue(call.audio_started)
        asyncio.run(go())

    def test_a_failed_first_send_never_started(self):
        async def go():
            a = _adapter()
            call = _session(a, _WS(fail_after=0))
            with self.assertRaises(adapter.PlaybackFailed):
                await call.play_pcm8k(b"\x00\x01" * 8000)
            self.assertFalse(call.audio_started, "a reply that never left claimed to have started")
        asyncio.run(go())
