"""Tests for Plivo callback signature verification (pure, no network)."""

import unittest

from multidict import CIMultiDict

from hermes_plivo_voice import utils as signature

TOKEN = "test-auth-token"
URL = "https://example.test/plivo/voice/answer"

# Deterministic vectors generated from plivo-python@989c589, the validator Plivo
# ships. Any implementation of the two schemes must reproduce them exactly.
GOLDEN_TOKEN = "FAKE_AUTH_TOKEN_1234567890"
GOLDEN_NONCE = "f4b1c2d3e5"
GOLDEN_URL = "https://example.com/plivo/inbound"
GOLDEN_PARAMS = {
    "From": "+14150000001",
    "To": "+14150000002",
    "Text": "test",
    "Type": "sms",
    "MessageUUID": "11111111-2222-3333-4444-555555555555",
}
GOLDEN_V3 = "BsYEsmZvb8pj7+RQtDfliZnZKIBlAmvq4t8a3d6MkXU="
GOLDEN_V2 = "4E0AIcpQLzoXN7DugSuQfu4KsoNikYFxTSG75WnCnMc="

# What Plivo POSTs to a voice answer webhook, reduced to the fields it signs.
ANSWER_PARAMS = {"CallUUID": "abc", "From": "+14155550100"}


class _Request:
    """The one thing verify_request reads. Case-insensitive, as aiohttp's is."""

    def __init__(self, headers):
        self.headers = CIMultiDict(headers)


class SignatureTests(unittest.TestCase):
    def test_signature_matches_recomputation(self):
        params = {"CallUUID": "abc", "From": "+14155550100", "To": "+14155550101"}
        nonce = "12345"
        sig = signature.compute_v3_signature(URL, params, nonce, TOKEN)
        self.assertTrue(signature.verify_v3(URL, params, sig, nonce, TOKEN))

    def test_wrong_token_is_rejected(self):
        params = {"CallUUID": "abc"}
        sig = signature.compute_v3_signature(URL, params, "n1", TOKEN)
        self.assertFalse(signature.verify_v3(URL, params, sig, "n1", "other-token"))

    def test_tampered_params_are_rejected(self):
        sig = signature.compute_v3_signature(URL, {"From": "+1"}, "n1", TOKEN)
        self.assertFalse(signature.verify_v3(URL, {"From": "+2"}, sig, "n1", TOKEN))

    def test_missing_signature_or_nonce_is_rejected(self):
        self.assertFalse(signature.verify_v3(URL, {}, None, "n1", TOKEN))
        self.assertFalse(signature.verify_v3(URL, {}, "sig", None, TOKEN))
        self.assertFalse(signature.verify_v3(URL, {}, "sig", "n1", ""))

    def test_any_signature_in_a_comma_list_is_accepted(self):
        params = {"CallUUID": "abc"}
        good = signature.compute_v3_signature(URL, params, "n1", TOKEN)
        self.assertTrue(signature.verify_v3(URL, params, f"bogus,{good},other", "n1", TOKEN))

    def test_no_query_and_no_params_omits_the_separator(self):
        # Plivo signs base.nonce, never base?.nonce
        expected = signature._hmac_base64(f"{URL}.n1", TOKEN)
        self.assertEqual(signature.compute_v3_signature(URL, {}, "n1", TOKEN), expected)

    def test_query_is_sorted_by_key(self):
        a = signature.compute_v3_signature(f"{URL}?b=2&a=1", {}, "n1", TOKEN)
        b = signature.compute_v3_signature(f"{URL}?a=1&b=2", {}, "n1", TOKEN)
        self.assertEqual(a, b)

    def test_params_are_order_independent(self):
        one = signature.compute_v3_signature(URL, {"a": "1", "b": "2"}, "n1", TOKEN)
        two = signature.compute_v3_signature(URL, {"b": "2", "a": "1"}, "n1", TOKEN)
        self.assertEqual(one, two)


class GoldenVectorTests(unittest.TestCase):
    def test_the_v3_construction_matches_the_plivo_sdk(self):
        self.assertEqual(
            signature.compute_v3_signature(
                GOLDEN_URL, GOLDEN_PARAMS, GOLDEN_NONCE, GOLDEN_TOKEN
            ),
            GOLDEN_V3,
        )

    def test_the_v2_construction_matches_the_plivo_sdk(self):
        self.assertEqual(
            signature.compute_v2_signature(GOLDEN_URL, GOLDEN_NONCE, GOLDEN_TOKEN),
            GOLDEN_V2,
        )

    def test_v2_ignores_both_the_query_and_the_params(self):
        self.assertEqual(
            signature.compute_v2_signature(
                f"{GOLDEN_URL}?token=abc", GOLDEN_NONCE, GOLDEN_TOKEN
            ),
            GOLDEN_V2,
        )


class RepeatedQueryKeyTests(unittest.TestCase):
    """Plivo groups a repeated query key's values and sorts within the group, so
    the digest cannot depend on the order the values arrived in."""

    def test_repeated_keys_sort_by_value_not_by_arrival(self):
        arrival = signature.compute_v3_signature(f"{URL}?a=1&a=0", {}, "n1", TOKEN)
        reversed_arrival = signature.compute_v3_signature(f"{URL}?a=0&a=1", {}, "n1", TOKEN)
        self.assertEqual(arrival, reversed_arrival)

    def test_the_sorted_query_string_matches_the_sdk_construction(self):
        self.assertEqual(
            signature._sorted_query_string("b=2&a=1&a=0"), "a=0&a=1&b=2"
        )


class HeaderFamilyTests(unittest.TestCase):
    """Plivo sends a signature under several headers at once and which one
    carries the matching value is not something the receiver can rely on, so a
    request is accepted when any family it carries matches."""

    def _v3_headers(self, header_name):
        sig = signature.compute_v3_signature(URL, ANSWER_PARAMS, "n1", TOKEN)
        return {header_name: sig, signature.V3_NONCE_HEADER: "n1"}

    def test_a_signature_under_the_plain_v3_header_is_accepted(self):
        request = _Request(self._v3_headers("X-Plivo-Signature-V3"))
        self.assertTrue(signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL))

    def test_a_signature_under_the_messaging_v3_header_is_accepted(self):
        request = _Request(self._v3_headers("X-Plivo-Signature-MA-V3"))
        self.assertTrue(signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL))

    def test_a_matching_family_is_accepted_alongside_a_non_matching_one(self):
        """The real wire case: both V3 headers arrive and only one matches."""
        headers = self._v3_headers("X-Plivo-Signature-MA-V3")
        headers["X-Plivo-Signature-V3"] = "not-the-one-that-matches"
        request = _Request(headers)
        self.assertTrue(signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL))

        headers = self._v3_headers("X-Plivo-Signature-V3")
        headers["X-Plivo-Signature-MA-V3"] = "not-the-one-that-matches"
        request = _Request(headers)
        self.assertTrue(signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL))

    def test_a_v2_family_signature_is_accepted(self):
        for name in signature.V2_SIGNATURE_HEADERS:
            request = _Request({
                name: signature.compute_v2_signature(URL, "n2", TOKEN),
                signature.V2_NONCE_HEADER: "n2",
            })
            self.assertTrue(
                signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL),
                f"{name} was not honoured",
            )

    def test_a_v2_nonce_never_validates_a_v3_digest(self):
        """Each family has its own nonce header; crossing them must not pass."""
        request = _Request({
            "X-Plivo-Signature-V3": signature.compute_v3_signature(
                URL, ANSWER_PARAMS, "n1", TOKEN
            ),
            signature.V2_NONCE_HEADER: "n1",
        })
        self.assertFalse(signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL))

    def test_an_unsigned_request_is_rejected(self):
        self.assertFalse(signature.verify_request(_Request({}), ANSWER_PARAMS, TOKEN, URL))

    def test_a_wrong_signature_under_every_header_is_rejected(self):
        request = _Request({
            "X-Plivo-Signature-V3": "wrong",
            "X-Plivo-Signature-MA-V3": "also-wrong",
            signature.V3_NONCE_HEADER: "n1",
            "X-Plivo-Signature-V2": "wrong",
            "X-Plivo-Signature-MA-V2": "also-wrong",
            signature.V2_NONCE_HEADER: "n2",
        })
        self.assertFalse(signature.verify_request(request, ANSWER_PARAMS, TOKEN, URL))


if __name__ == "__main__":
    unittest.main()


class LoggableNumberTests(unittest.TestCase):
    """A number reaches the log in a form Hermes will redact, or not at all.

    agent.redact.redact_sensitive_text masks a number only when it carries a
    leading plus. Verified against it: '+919448678165' becomes '+919****8165'
    and the bare '919448678165' passes through untouched. Plivo sends numbers
    bare on its callbacks, so the outbound answer line logged a caller's full
    number until this was added.
    """

    def test_a_bare_number_gains_the_plus_redaction_needs(self):
        self.assertEqual(signature.loggable_number("919448678165"), "+919448678165")

    def test_an_e164_number_is_unchanged(self):
        self.assertEqual(signature.loggable_number("+919448678165"), "+919448678165")

    def test_surrounding_space_does_not_defeat_it(self):
        self.assertEqual(signature.loggable_number("  919448678165 "), "+919448678165")

    def test_an_empty_value_stays_empty_rather_than_becoming_a_lone_plus(self):
        for empty in ("", None, "   ", "+"):
            self.assertEqual(signature.loggable_number(empty), "")

    def test_the_result_is_what_hermes_actually_masks(self):
        """Driven against Hermes' own redactor, not against an assumption."""
        try:
            from agent.redact import redact_sensitive_text
        except Exception:  # pragma: no cover - outside a Hermes runtime
            self.skipTest("agent.redact unavailable")
        bare = "919448678165"
        self.assertIn(bare, redact_sensitive_text(f"call to {bare}"))
        masked = redact_sensitive_text(f"call to {signature.loggable_number(bare)}")
        self.assertNotIn(bare, masked, "the number survived redaction")
        self.assertIn("****", masked)
