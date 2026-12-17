"""Tests for the answer webhook: what gets signed, and what answers a caller.

Plivo signs the answer URL it was configured with. If that URL carries a query
string, the query belongs to the URL portion of the canonical string and the
POST body belongs to the parameter portion. Merging the two counts the query
keys twice, so a query-bearing answer URL can never round-trip.
"""

import asyncio
import inspect
import unittest
from unittest.mock import patch
from urllib.parse import parse_qsl

from multidict import CIMultiDict

from hermes_plivo_voice import adapter, audio_streaming, setup, utils

TOKEN = "test-auth-token"
BASE = "https://voice.example.test"
BODY = {"CallUUID": "cu-1", "From": "+14155550100", "To": "+14155550101"}


class _Request:
    """The four things the answer handler reads off an aiohttp request."""

    def __init__(self, body, headers, query_string=""):
        self._body = body
        self.headers = CIMultiDict(headers)
        self.query_string = query_string
        # Present so a handler that reads the parsed query still runs here.
        self.query = dict(parse_qsl(query_string, keep_blank_values=True))

    async def post(self):
        return dict(self._body)


# The numbers this suite dials on an outbound leg. Outbound refuses an empty
# list, so a fixture that left it empty would fail every outbound test on
# authorization before it reached what the test is actually about. Tests that
# exercise the outbound allowlist itself pass their own set.
_DIALLED = {"919448678165", "14155550101"}
# The number this suite calls in from. An inbound caller nobody listed is refused.
_CALLERS = {"14155550100"}


def _adapter(public_base=BASE, *, destinations=_DIALLED):
    with (
        patch.object(adapter, "Platform", lambda n: n),
        patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
    ):
        a = adapter.PlivoVoiceAdapter(object())
    a._calls = {}
    a._public_base = public_base
    a._insecure_no_signature = False
    a._allowed_callers = set(_CALLERS)
    a._allowed_destinations = set(destinations)
    return a


def _signed(query_string="", *, params=None, nonce="n1"):
    """A request signed the way Plivo signs one: query in the URL, body as params."""
    url = f"{BASE}{setup.ANSWER_PATH}"
    if query_string:
        url = f"{url}?{query_string}"
    sig = utils.compute_v3_signature(url, params if params is not None else BODY, nonce, TOKEN)
    return _Request(
        BODY,
        {"X-Plivo-Signature-V3": sig, utils.V3_NONCE_HEADER: nonce},
        query_string=query_string,
    )


def _answer(a, request):
    with patch.object(setup, "_get_scoped_secret", lambda name, default=None: TOKEN):
        return asyncio.run(a._handle_answer(request))


class SignedUrlTests(unittest.TestCase):
    def test_an_answer_url_without_a_query_is_accepted(self):
        response = _answer(_adapter(), _signed())
        self.assertEqual(response.status, 200)
        self.assertIn("<Stream", response.text)

    def test_an_answer_url_carrying_a_query_is_accepted(self):
        response = _answer(_adapter(), _signed("tenant=acme"))
        self.assertEqual(response.status, 200, "a query-bearing answer URL was rejected")
        self.assertIn("<Stream", response.text)

    def test_a_repeated_query_key_is_accepted(self):
        response = _answer(_adapter(), _signed("tag=b&tag=a"))
        self.assertEqual(response.status, 200)

    def test_a_query_key_signed_as_a_post_param_is_rejected(self):
        """The double-count the merge produced: signing the query into the
        parameter concatenation must not be what this endpoint accepts."""
        merged = dict(BODY, tenant="acme")
        sig = utils.compute_v3_signature(
            f"{BASE}{setup.ANSWER_PATH}", merged, "n1", TOKEN
        )
        request = _Request(
            BODY,
            {"X-Plivo-Signature-V3": sig, utils.V3_NONCE_HEADER: "n1"},
            query_string="tenant=acme",
        )
        self.assertEqual(_answer(_adapter(), request).status, 403)

    def test_a_signature_over_a_different_public_base_is_rejected(self):
        a = _adapter(public_base="https://someone-else.example.test")
        self.assertEqual(_answer(a, _signed()).status, 403)

    def test_an_unsigned_request_is_rejected(self):
        self.assertEqual(_answer(_adapter(), _Request(BODY, {})).status, 403)


class CallbackMethodTests(unittest.TestCase):
    """The canonical string has a POST form and a GET form. This plugin is
    POST-only by construction, which is what lets the signer take no method:
    it registers only a POST route and writes ``answer_method: POST`` on every
    Plivo application it provisions, so a GET can never reach the signer."""

    def test_the_answer_route_is_registered_for_post_only(self):
        source = inspect.getsource(adapter.PlivoVoiceAdapter.connect)
        self.assertIn("add_post(setup.ANSWER_PATH", source)
        self.assertNotIn("add_get(setup.ANSWER_PATH", source)

    def test_every_provisioned_answer_url_is_written_with_the_post_method(self):
        source = inspect.getsource(setup.auto_wire)
        self.assertEqual(
            source.count('"answer_url":'),  # a write; the read has no colon
            source.count('"answer_method": "POST"'),
            "a provisioning write sets answer_url without pinning the method",
        )


class StreamUrlTests(unittest.TestCase):
    """The answer document hands Plivo the media stream URL. Deriving it by
    rewriting a literal https:// meant any other scheme survived into a Stream
    element, where a URL that is not a WebSocket URL cannot connect."""

    def test_the_stream_url_is_a_websocket_url_whatever_was_configured(self):
        a = _adapter()
        for configured in (
            "example.com",
            "http://example.com",
            "https://example.com",
            "ws://example.com",
            "wss://example.com/plivo/voice/ws",
            "httpx.example.com",
        ):
            a._public_base = setup._normalize_base(configured)
            url = a._public_ws_url
            self.assertTrue(url.startswith("wss://"), f"{configured!r} yielded {url!r}")
            self.assertTrue(url.endswith(setup.WS_PATH), f"{configured!r} yielded {url!r}")

    def test_a_base_that_was_never_normalised_still_yields_a_websocket_url(self):
        """The base is also set from a spawned tunnel and from a re-wire after
        that tunnel moved, so the property cannot assume a normalised value."""
        a = _adapter(public_base="http://example.com")
        self.assertEqual(a._public_ws_url, f"wss://example.com{setup.WS_PATH}")

    def test_an_unresolved_public_base_yields_no_stream_url(self):
        a = _adapter(public_base=None)
        self.assertEqual(a._public_ws_url, "")

    def test_the_answer_document_streams_to_that_url(self):
        a = _adapter()
        response = _answer(a, _signed())
        self.assertIn(f">{a._public_ws_url}?t=", response.text)


if __name__ == "__main__":
    unittest.main()


class XmlEscapingTests(unittest.TestCase):
    """The answer document is XML, so every interpolated value must be escaped."""

    def test_the_stream_url_is_escaped(self):
        xml = audio_streaming.answer_xml("wss://h/x?a=1&b=2")
        self.assertIn("a=1&amp;b=2", xml)
        self.assertNotIn("a=1&b=2", xml)

    def test_a_spoken_line_cannot_inject_elements(self):
        xml = audio_streaming.hangup_xml("bye </Speak><Stream>wss://evil</Stream>")
        self.assertNotIn("<Stream>", xml)
        self.assertIn("&lt;/Speak&gt;", xml)

    def test_the_content_type_is_quoted(self):
        xml = audio_streaming.answer_xml("wss://h/x", 'audio/x-l16;rate=8000" evil="1')
        self.assertNotIn(' evil="1"', xml)

    def test_a_normal_document_is_unchanged_in_shape(self):
        xml = audio_streaming.answer_xml("wss://h/media")
        self.assertIn('bidirectional="true"', xml)
        self.assertIn('keepCallAlive="true"', xml)
        self.assertIn("wss://h/media</Stream>", xml)


class OutboundDirectionTests(unittest.TestCase):
    """On an outbound leg the remote party is To, because From is our number.

    The allowlist and the gateway principal both have to name the human, not the
    Plivo number placing the call. Reading From on an outbound leg would
    authorize the account against itself, which is the same shape as the bug
    that once reported the call UUID as the gateway user id and made a
    configured allowlist deny every caller.
    """

    OURS = "+14155550100"
    THEM = "+919448678165"

    def _answer_with(self, direction, *, allowed=None, destinations=None):
        body = {
            "CallUUID": "cu-out-1",
            "From": self.OURS,
            "To": self.THEM,
            "Direction": direction,
        }
        url = f"{BASE}{setup.ANSWER_PATH}"
        sig = utils.compute_v3_signature(url, body, "n1", TOKEN)
        request = _Request(
            body, {"X-Plivo-Signature-V3": sig, utils.V3_NONCE_HEADER: "n1"}
        )
        a = _adapter(**({} if destinations is None else {"destinations": destinations}))
        if allowed is not None:
            a._allowed_callers = set(allowed)
        a._callers = {}
        a._stream_tokens = {}
        resp = _answer(a, request)
        return a, resp

    def test_an_outbound_call_records_the_person_called(self):
        a, resp = self._answer_with("outbound")
        self.assertEqual(resp.status, 200)
        self.assertEqual(
            a._callers["cu-out-1"][0], self.THEM,
            "recorded our own number as the remote party",
        )

    def test_an_inbound_call_still_records_the_person_calling(self):
        a, resp = self._answer_with("inbound")
        self.assertEqual(resp.status, 200)
        self.assertEqual(a._callers["cu-out-1"][0], self.OURS)

    def test_a_missing_direction_is_treated_as_inbound(self):
        """Plivo has always sent From for inbound, so absence must not flip it."""
        a, _resp = self._answer_with("")
        self.assertEqual(a._callers["cu-out-1"][0], self.OURS)

    def test_the_outbound_list_is_applied_to_the_person_called(self):
        """Outbound is gated by its own list, naming the person, not our number."""
        _, resp = self._answer_with("outbound", destinations={"919448678165"})
        self.assertEqual(resp.status, 200)
        _, refused = self._answer_with("outbound", destinations={"14155559999"})
        self.assertIn("not authorised to be called", refused.text)

    def test_the_inbound_list_does_not_grant_outbound(self):
        """The two lists never consult each other, in either direction."""
        _, resp = self._answer_with(
            "outbound", allowed={"919448678165"}, destinations=set(),
        )
        self.assertIn("not authorised to be called", resp.text)

    def test_the_outbound_list_does_not_grant_inbound(self):
        _, resp = self._answer_with(
            "inbound", allowed={"919448678165"}, destinations={"14155550100"},
        )
        self.assertIn("not authorised to reach", resp.text)

    def test_with_no_inbound_list_the_caller_is_told_rather_than_left_in_silence(self):
        with patch.dict("os.environ", {"GATEWAY_ALLOW_ALL_USERS": "", "GATEWAY_ALLOWED_USERS": ""}):
            a, resp = self._answer_with("inbound", allowed=set())
        self.assertIn("not authorised to reach", resp.text)
        self.assertNotIn("<Stream", resp.text)
        self.assertNotIn("cu-out-1", a._callers)

    def test_an_allowed_destination_is_answered(self):
        _a, resp = self._answer_with("outbound", allowed={self.THEM})
        self.assertEqual(resp.status, 200)
        self.assertNotIn("not authorised", resp.text)


class OutboundLogRedactionTests(unittest.TestCase):
    """The number in the outbound answer line must be maskable.

    Hermes' redactor masks a number only when it carries a leading plus, and
    Plivo sends numbers bare on its callbacks, so logging the callback value
    straight through put a caller's full number in the log. Verified against
    agent.redact in tests/test_utils.py; this checks the call site passes the
    form that redactor recognises.
    """

    def test_the_number_is_logged_in_the_form_redaction_masks(self):
        logs = []
        body = {
            "CallUUID": "cu-out-2",
            "From": "+14155550100",
            "To": "919448678165",          # bare, the way Plivo sends it
            "Direction": "outbound",
        }
        sig = utils.compute_v3_signature(
            f"{BASE}{setup.ANSWER_PATH}", body, "n1", TOKEN
        )
        request = _Request(
            body, {"X-Plivo-Signature-V3": sig, utils.V3_NONCE_HEADER: "n1"}
        )
        a = _adapter()
        a._callers = {}
        a._stream_tokens = {}
        with patch.object(adapter.logger, "info",
                          lambda m, *args: logs.append(m % args if args else m)):
            _answer(a, request)
        line = next((m for m in logs if "outbound call to" in m), None)
        self.assertIsNotNone(line, "the outbound answer was not logged at all")
        self.assertIn("+919448678165", line,
                      "logged the bare number, which redaction leaves in full")


class ReAnswerTests(unittest.TestCase):
    """keepCallAlive means one leg can be answered more than once.

    The answer document asks Plivo to hold the call up when the media socket
    closes, so Plivo comes back to this callback for the next instruction. That
    is how a dropped socket rejoins its own call, and it must still be served a
    stream. What it must not be served is a second opening turn, because the
    conversation is already under way and the agent would talk over it.

    Observed on 2026-08-28: a hangup at 18:25:25 was followed by a fresh answer
    callback at 18:25:26.
    """

    THEM = "+919448678165"

    def _answer_twice(self, direction="outbound"):
        body = {
            "CallUUID": "cu-rejoin",
            "From": "+14155550100",
            "To": self.THEM,
            "Direction": direction,
        }
        sig = utils.compute_v3_signature(
            f"{BASE}{setup.ANSWER_PATH}", body, "n1", TOKEN
        )
        a = _adapter()

        def _one():
            request = _Request(
                body, {"X-Plivo-Signature-V3": sig, utils.V3_NONCE_HEADER: "n1"}
            )
            with patch.object(setup, "take_call_purpose", lambda _uuid: ""):
                return _answer(a, request)

        first = _one()
        openings_after_first = dict(a._openings)
        # The media stream would normally consume it; nothing here starts one.
        a._openings.clear()
        second = _one()
        return a, first, second, openings_after_first

    def test_the_first_answer_owes_the_leg_an_opening(self):
        _a, first, _second, openings = self._answer_twice()
        self.assertEqual(first.status, 200)
        self.assertEqual(
            openings.get("cu-rejoin"), adapter.OPENING_WITHOUT_A_PURPOSE,
            "an outbound leg that is never opened leaves the callee in silence",
        )

    def test_a_re_answer_owes_no_opening(self):
        a, _first, _second, _openings = self._answer_twice()
        self.assertEqual(
            a._openings, {},
            "re-opening a conversation already in progress talks over it",
        )

    def test_a_re_answer_is_still_served_a_stream(self):
        _a, _first, second, _openings = self._answer_twice()
        self.assertEqual(second.status, 200)
        self.assertIn("<Stream", second.text)

    def test_each_answer_mints_its_own_stream_token(self):
        """A reconnect cannot be expected to present the first leg's token."""
        _a, first, second, _openings = self._answer_twice()
        self.assertNotEqual(first.text, second.text)

    def test_an_inbound_leg_is_recorded_as_answered_too(self):
        """Whoever dialled speaks first, so an inbound leg is owed no opening.

        Recorded regardless, because the record is what tells a re-answer from a
        first answer and an inbound call can lose its socket just as easily.
        """
        a, _first, _second, openings = self._answer_twice(direction="inbound")
        self.assertEqual(openings, {})
        self.assertIn("cu-rejoin", a._answered)

    def test_a_leg_older_than_any_call_is_forgotten(self):
        a = _adapter()
        a._answered = {"cu-ancient": 0.0}
        with patch.object(adapter.time, "monotonic", lambda: 10_000.0):
            a._prune_answered()
        self.assertEqual(
            a._answered, {},
            "remembering a leg forever makes a new call look like a reconnect",
        )

    def test_a_leg_inside_the_window_is_kept(self):
        a = _adapter()
        with patch.object(adapter.time, "monotonic", lambda: 100.0):
            a._answered = {"cu-live": 100.0}
            a._prune_answered()
        self.assertIn("cu-live", a._answered)


class PurposeFramingTests(unittest.TestCase):
    """The purpose must reach the agent as an instruction, not as speech.

    The opening is dispatched to the agent the same way a caller's transcribed
    words are, so a purpose sent raw reads as the person on the phone speaking.
    Observed on 2026-09-01: a purpose of "Did you have breakfast? What did you
    have?" made the agent reply that it had not eaten, instead of asking. An
    imperative phrasing happened to survive, which is why this went unnoticed.
    """

    QUESTION = "Did you have breakfast? What did you have?"

    def _opening_for(self, purpose):
        body = {
            "CallUUID": "cu-purpose",
            "From": "+14155550100",
            "To": "+919448678165",
            "Direction": "outbound",
        }
        sig = utils.compute_v3_signature(f"{BASE}{setup.ANSWER_PATH}", body, "n1", TOKEN)
        request = _Request(body, {"X-Plivo-Signature-V3": sig, utils.V3_NONCE_HEADER: "n1"})
        a = _adapter()
        with patch.object(setup, "take_call_purpose", lambda _uuid: purpose):
            _answer(a, request)
        return a._openings.get("cu-purpose", "")

    def test_the_purpose_is_not_dispatched_raw(self):
        opening = self._opening_for(self.QUESTION)
        self.assertNotEqual(
            opening, self.QUESTION,
            "the purpose reached the agent unframed, so it reads as the callee speaking",
        )

    def test_the_purpose_text_still_reaches_the_agent(self):
        self.assertIn(self.QUESTION, self._opening_for(self.QUESTION))

    def test_the_framing_says_it_is_not_addressed_to_the_agent(self):
        opening = self._opening_for(self.QUESTION)
        self.assertIn("never answer it yourself", opening)

    def test_the_framing_says_the_person_has_not_spoken(self):
        """Without this the agent replies to an utterance that never happened."""
        self.assertIn("have not said", self._opening_for(self.QUESTION))

    def test_a_purpose_produces_a_longer_opening_than_itself(self):
        opening = self._opening_for("ask about the deploy")
        self.assertGreater(len(opening), len("ask about the deploy") + 100)

    def test_no_purpose_still_uses_the_plain_opening(self):
        self.assertEqual(self._opening_for(""), adapter.OPENING_WITHOUT_A_PURPOSE)

    def test_the_two_openings_are_different_strings(self):
        self.assertNotEqual(
            adapter.OPENING_WITH_A_PURPOSE, adapter.OPENING_WITHOUT_A_PURPOSE
        )
