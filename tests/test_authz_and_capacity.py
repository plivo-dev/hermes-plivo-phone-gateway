"""Tests for who the gateway thinks the caller is, and how many calls are served.

The gateway matches its own allowlist against ``source.user_id``. Sending a call
identifier there made ``PLIVO_VOICE_ALLOWED_USERS`` match nothing, so configuring
the allowlist denied every caller it was meant to admit.
"""

import asyncio
import unittest
from unittest.mock import patch

from hermes_plivo_voice import adapter


class _Cfg:
    enabled = True
    token = ""
    api_key = ""

    def __init__(self) -> None:
        self.extra: dict = {}


def _adapter():
    with (
        patch.object(adapter, "Platform", lambda n: n),
        patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
    ):
        a = adapter.PlivoVoiceAdapter(_Cfg())
    a._calls = {}
    return a


class PrincipalTests(unittest.TestCase):
    def _dispatch(self, caller):
        captured = {}

        async def go():
            a = _adapter()
            call = adapter.CallSession(chat_id="cu-1", ws=None, stream_id="s1")
            call.caller_number = caller

            def build_source(**kw):
                captured.update(kw)
                return object()

            with (
                patch.object(a, "build_source", build_source),
                patch.object(a, "handle_message", lambda ev: asyncio.sleep(0)),
            ):
                await a._dispatch_to_agent(call, "hello")
                await asyncio.sleep(0)

        asyncio.run(go())
        return captured

    def test_the_callers_number_is_the_principal(self):
        captured = self._dispatch("+919448678165")
        self.assertEqual(
            captured["user_id"],
            "+919448678165",
            "the gateway allowlist is written in numbers and matches on user_id",
        )

    def test_the_call_remains_its_own_conversation(self):
        captured = self._dispatch("+919448678165")
        self.assertEqual(captured["chat_id"], "cu-1")

    def test_an_unknown_number_falls_back_to_the_call_id(self):
        """Fail closed. A configured allowlist must not match an unknown caller."""
        captured = self._dispatch("")
        self.assertEqual(captured["user_id"], "cu-1")
        self.assertNotEqual(captured["user_id"], "")


class CapacityTests(unittest.TestCase):
    """A cap on simultaneous calls, so a runaway cannot exhaust the host."""

    def test_below_the_limit_a_call_is_accepted(self):
        a = _adapter()
        a._max_concurrent = 2
        a._calls = {"a": object()}
        self.assertFalse(a._at_capacity())

    def test_at_the_limit_a_call_is_turned_away(self):
        a = _adapter()
        a._max_concurrent = 2
        a._calls = {"a": object(), "b": object()}
        self.assertTrue(a._at_capacity())

    def test_zero_removes_the_limit(self):
        a = _adapter()
        a._max_concurrent = 0
        a._calls = {str(i): object() for i in range(500)}
        self.assertFalse(a._at_capacity())

    def test_the_turn_away_document_ends_the_call_and_says_why(self):
        xml = adapter.audio_streaming.hangup_xml(adapter.AT_CAPACITY_MESSAGE)
        self.assertIn("<Hangup/>", xml)
        self.assertIn("busy", xml.lower())
        self.assertNotIn("<Stream", xml)

    def test_the_default_is_generous_but_finite(self):
        self.assertGreater(adapter.DEFAULT_MAX_CONCURRENT_CALLS, 1)
        self.assertLess(adapter.DEFAULT_MAX_CONCURRENT_CALLS, 1000)


class LiveCallRetentionTests(unittest.TestCase):
    """Pruning must never drop the number of a call still in progress.

    The stream token TTL is 300 seconds and the default maximum call length is
    600, so a long call outlives its token. The caller's number is now the
    principal the gateway authorizes against, so losing it mid-call would deny
    that call its own keepAlive reconnect.
    """

    def test_a_live_call_keeps_its_number_past_the_token_ttl(self):
        a = _adapter()
        stale = adapter.time.monotonic() - adapter.STREAM_TOKEN_TTL_SECONDS - 60
        a._callers["live"] = ("+919448678165", stale)
        a._calls["live"] = adapter.CallSession(chat_id="live", ws=None, stream_id="s1")
        a._prune_callers()
        self.assertIn("live", a._callers, "a call in progress lost its principal")
        self.assertEqual(a._callers["live"][0], "+919448678165")

    def test_an_abandoned_call_is_still_pruned(self):
        a = _adapter()
        stale = adapter.time.monotonic() - adapter.STREAM_TOKEN_TTL_SECONDS - 60
        a._callers["abandoned"] = ("+15550001111", stale)
        a._prune_callers()
        self.assertNotIn("abandoned", a._callers)

    def test_the_ttl_really_is_shorter_than_the_call_cap(self):
        """The premise of this whole guard. If it stops holding, revisit it."""
        self.assertLess(adapter.STREAM_TOKEN_TTL_SECONDS, 600.0)


class CapacityUnderABurstTests(unittest.TestCase):
    """A call reaches _calls only at its start frame, long after the webhook.

    Counting live calls alone let every caller in a simultaneous burst past the
    cap together, which is the one case the cap exists for.
    """

    def _at_cap(self, limit=2):
        a = _adapter()
        a._max_concurrent = limit
        a._stream_tokens = {}
        return a

    def test_answered_calls_awaiting_their_stream_count(self):
        a = self._at_cap(2)
        a._mint_stream_token()
        a._mint_stream_token()
        self.assertTrue(
            a._at_capacity(),
            "a burst of answered calls passed the cap before any of them streamed",
        )

    def test_a_claimed_token_stops_counting_as_pending(self):
        a = self._at_cap(2)
        token = a._mint_stream_token()
        a._mint_stream_token()
        self.assertTrue(a._at_capacity())
        # The stream opened, so this call is now counted through _calls instead.
        self.assertTrue(a._stream_token_valid(token))
        self.assertFalse(a._at_capacity())

    def test_a_claimed_token_still_admits_a_reconnect(self):
        a = self._at_cap(0)
        token = a._mint_stream_token()
        self.assertTrue(a._stream_token_valid(token))
        self.assertTrue(
            a._stream_token_valid(token),
            "keepCallAlive reconnects need the token to remain usable",
        )

    def test_an_expired_token_counts_for_nothing(self):
        a = self._at_cap(1)
        a._stream_tokens = {"old": (adapter.time.monotonic() - 1, False)}
        self.assertFalse(a._at_capacity())
        self.assertFalse(a._stream_token_valid("old"))

    def test_live_calls_and_pending_calls_are_summed(self):
        a = self._at_cap(3)
        a._calls = {"a": object(), "b": object()}
        a._mint_stream_token()
        self.assertEqual(a._calls_in_flight(), 3)
        self.assertTrue(a._at_capacity())
