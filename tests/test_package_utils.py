"""The single seam between this plugin and the Plivo tools package.

Decided with Vyas: the tools package owns make_call, this plugin owns what a call
answered by Hermes needs to know, and there is no second tool. So the tools
package calls in here when it is about to place a call.

Sync and standard-library only, because hermes_plivo.rest.make_call is sync and
uses urllib.request. An async entry point would force it to run an event loop it
does not otherwise need.
"""
import json
import os
import pathlib
import unittest
import unittest.mock
from unittest.mock import patch
from urllib import error as urllib_error

from hermes_plivo_voice import package_utils, setup


class _Resp:
    def __init__(self, payload):
        self._payload = json.dumps(payload).encode()

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _HealthResp:
    """The health route answers text, and only its status is read."""

    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _with_plivo(pages, creds=True, health=200):
    """Patch the HTTP call and the credential reads. ``pages`` is a list of
    Application list responses, so pagination can be exercised.

    The reachability probe shares the patch, so health requests are answered
    separately and do not consume a page. ``health`` may be a status code or an
    exception to raise, which is how an unreachable gateway is exercised."""
    calls = []

    def _urlopen(req, timeout=None):
        calls.append(req.full_url)
        if setup.HEALTH_PATH in req.full_url:
            if isinstance(health, BaseException):
                raise health
            return _HealthResp(health)
        pages_seen = [c for c in calls if setup.HEALTH_PATH not in c]
        return _Resp(pages[len(pages_seen) - 1])

    secrets = {
        "PLIVO_AUTH_ID": "aid",
        "PLIVO_AUTH_TOKEN": "tok",
        "PLIVO_PHONE_NUMBER": "+912269124278",
    } if creds else {}
    return (
        patch.object(package_utils.urllib.request, "urlopen", _urlopen),
        patch.object(setup, "_get_scoped_secret",
                     lambda name, default=None: secrets.get(name, default)),
        calls,
    )


class AnswerForOutboundTests(unittest.TestCase):
    def test_it_returns_plivos_answer_url_and_post(self):
        """POST matters. The answer route is registered POST-only, and the tools
        package defaults to GET, which would be a 405 and a dropped leg."""
        app = setup.app_name_for("+912269124278")
        p1, p2, _ = _with_plivo([{
            "objects": [{"app_name": app,
                         "answer_url": "https://t.test/plivo/voice/answer"}],
            "meta": {},
        }])
        with p1, p2:
            self.assertEqual(
                package_utils.answer_for_outbound(),
                ("https://t.test/plivo/voice/answer", "POST"),
            )

    def test_the_method_is_post_not_the_tools_default(self):
        self.assertEqual(package_utils.ANSWER_METHOD, "POST")

    def test_no_matching_application_returns_none(self):
        """None leaves the tools package on its own default, which is how a
        tools-only installation keeps its existing behaviour."""
        p1, p2, _ = _with_plivo([{"objects": [{"app_name": "someone-else"}],
                                  "meta": {}}])
        with p1, p2:
            self.assertIsNone(package_utils.answer_for_outbound())

    def test_it_pages_until_it_finds_the_application(self):
        """Plivo returns twenty per page, and a single read would miss ours."""
        app = setup.app_name_for("+912269124278")
        p1, p2, calls = _with_plivo([
            {"objects": [{"app_name": "other"}], "meta": {"next": "/x?offset=20"}},
            {"objects": [{"app_name": app, "answer_url": "https://t.test/a"}],
             "meta": {}},
        ])
        with p1, p2:
            self.assertEqual(package_utils.answer_for_outbound(), ("https://t.test/a", "POST"))
        self.assertEqual(len(calls), 2)
        self.assertIn("offset=20", calls[1])

    def test_missing_credentials_returns_none_without_a_request(self):
        p1, p2, calls = _with_plivo([{}], creds=False)
        with p1, p2:
            self.assertIsNone(package_utils.answer_for_outbound())
        self.assertEqual(calls, [], "asked Plivo with no credentials")

    def test_a_network_failure_returns_none_rather_than_raising(self):
        """Never break a call the tools package could still place its own way."""
        def _boom(req, timeout=None):
            raise OSError("connection reset")

        with (
            patch.object(package_utils.urllib.request, "urlopen", _boom),
            patch.object(setup, "_get_scoped_secret",
                         lambda name, default=None: {
                             "PLIVO_AUTH_ID": "aid", "PLIVO_AUTH_TOKEN": "tok",
                             "PLIVO_PHONE_NUMBER": "+912269124278",
                         }.get(name, default)),
        ):
            self.assertIsNone(package_utils.answer_for_outbound())

    def test_malformed_json_returns_none(self):
        class _Bad:
            def read(self):
                return b"not json"

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        with (
            patch.object(package_utils.urllib.request, "urlopen",
                         lambda req, timeout=None: _Bad()),
            patch.object(setup, "_get_scoped_secret",
                         lambda name, default=None: {
                             "PLIVO_AUTH_ID": "aid", "PLIVO_AUTH_TOKEN": "tok",
                             "PLIVO_PHONE_NUMBER": "+912269124278",
                         }.get(name, default)),
        ):
            self.assertIsNone(package_utils.answer_for_outbound())


class NotePurposeTests(unittest.TestCase):
    """Recorded after placing, because the UUID does not exist before."""

    def setUp(self):
        import os
        import tempfile
        self._p = patch.dict(os.environ, {"HERMES_HOME": tempfile.mkdtemp()},
                             clear=False)
        self._p.start()
        self.addCleanup(self._p.stop)

    def test_a_purpose_round_trips_to_the_opening_turn(self):
        package_utils.record_call_purpose("rq-1", "ask about the delivery")
        self.assertEqual(setup.take_call_purpose("rq-1"), "ask about the delivery")

    def test_an_empty_purpose_records_nothing(self):
        package_utils.record_call_purpose("rq-2", "")
        self.assertEqual(setup.take_call_purpose("rq-2"), "")

    def test_it_is_read_once(self):
        package_utils.record_call_purpose("rq-3", "say hello")
        self.assertEqual(setup.take_call_purpose("rq-3"), "say hello")
        self.assertEqual(setup.take_call_purpose("rq-3"), "")


class NoToolIsRegisteredTests(unittest.TestCase):
    """The voice plugin ships no outbound tool, by decision.

    Two implementations of the same tool across two packages would drift apart,
    which is why make_call stays in the tools package and this plugin only tells
    it where to answer.
    """

    def test_register_adds_a_platform_and_no_tools(self):
        from hermes_plivo_voice import adapter
        tools, platforms = [], []

        class _Ctx:
            def register_tool(self, **kw):
                tools.append(kw.get("name"))

            def register_platform(self, **kw):
                platforms.append(kw.get("name"))

        adapter.register(_Ctx())
        self.assertEqual(tools, [], "the plugin registered a tool again")
        self.assertEqual(platforms, ["plivo_voice"])

    def test_the_old_tool_module_is_gone(self):
        with self.assertRaises(ImportError):
            from hermes_plivo_voice import call_tool  # noqa: F401


if __name__ == "__main__":
    unittest.main()


class ReachabilityRefusalTests(unittest.TestCase):
    """A gateway that is installed but not serving must not place a call.

    The answer URL is the whole call. Handing Plivo one that does not serve
    produces a leg that connects, plays nothing and bills, which reads to the
    person who placed it as the agent ignoring them. Refusing says why instead.

    The three verdicts are not interchangeable, and the difference cost a day
    once already. A hostname that will not resolve *here* is a fault in this
    machine's resolver and says nothing about Plivo, who resolve it with their
    own. Only a connection that is refused or times out to a name that did
    resolve means the tunnel is down.
    """

    APP = "https://t.test/plivo/voice/answer"

    def _answer_with_health(self, health):
        app = setup.app_name_for("+912269124278")
        p1, p2, calls = _with_plivo(
            [{"objects": [{"app_name": app, "answer_url": self.APP}], "meta": {}}],
            health=health,
        )
        return p1, p2, calls

    def test_a_serving_gateway_is_used(self):
        p1, p2, _ = self._answer_with_health(200)
        with p1, p2:
            self.assertEqual(package_utils.answer_for_outbound(), (self.APP, "POST"))

    def test_the_probe_asks_the_health_route_not_the_answer_route(self):
        """A probe is not a call, so it must not hit a live webhook."""
        p1, p2, calls = self._answer_with_health(200)
        with p1, p2:
            package_utils.answer_for_outbound()
        probes = [c for c in calls if setup.HEALTH_PATH in c]
        self.assertEqual(probes, ["https://t.test/plivo/voice/health"])

    def test_a_refused_connection_blocks_the_call(self):
        p1, p2, _ = self._answer_with_health(
            package_utils.urllib.error.URLError(ConnectionRefusedError("refused"))
        )
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable):
            package_utils.answer_for_outbound()

    def test_a_non_200_blocks_the_call(self):
        p1, p2, _ = self._answer_with_health(503)
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable):
            package_utils.answer_for_outbound()

    def test_an_http_error_blocks_the_call(self):
        p1, p2, _ = self._answer_with_health(
            package_utils.urllib.error.HTTPError(
                "https://t.test/plivo/voice/health", 502, "bad gateway", {}, None
            )
        )
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable):
            package_utils.answer_for_outbound()

    def test_a_local_lookup_failure_does_not_block_the_call(self):
        """Plivo resolve the name themselves, so our resolver is not the judge."""
        p1, p2, _ = self._answer_with_health(
            package_utils.urllib.error.URLError(package_utils.socket.gaierror("no such host"))
        )
        with p1, p2:
            self.assertEqual(package_utils.answer_for_outbound(), (self.APP, "POST"))

    def test_the_refusal_says_what_to_check(self):
        p1, p2, _ = self._answer_with_health(
            package_utils.urllib.error.URLError(ConnectionRefusedError("refused"))
        )
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable) as caught:
            package_utils.answer_for_outbound()
        self.assertIn("READY", str(caught.exception))

    def test_the_refusal_is_marked_for_the_tools_package(self):
        """hermes_plivo.rest tells this apart by attribute, not by import."""
        self.assertIs(package_utils.GatewayUnreachable.plivo_block_call, True)

    def test_no_answer_url_is_still_not_a_refusal(self):
        """Absent is not broken. A tools-only install keeps its own default."""
        p1, p2, calls = _with_plivo(
            [{"objects": [{"app_name": "someone-else"}], "meta": {}}]
        )
        with p1, p2:
            self.assertIsNone(package_utils.answer_for_outbound())
        self.assertEqual([c for c in calls if setup.HEALTH_PATH in c], [])

    def test_a_hand_wired_answer_url_is_not_probed(self):
        """Nothing composed it, so there is no health route to infer."""
        app = setup.app_name_for("+912269124278")
        p1, p2, calls = _with_plivo(
            [{"objects": [{"app_name": app,
                           "answer_url": "https://elsewhere.test/custom"}],
              "meta": {}}],
        )
        with p1, p2:
            self.assertEqual(
                package_utils.answer_for_outbound(),
                ("https://elsewhere.test/custom", "POST"),
            )
        self.assertEqual([c for c in calls if setup.HEALTH_PATH in c], [])


class AnswerUrlShapeTests(unittest.TestCase):
    """The guard must not fail open on a hand-edited answer URL.

    It used to decide whether it could infer the health route by string-matching
    the end of the answer URL. A trailing slash or a query string therefore made
    it skip the probe and report verified, so the one safety check silently did
    not apply to exactly the URLs most likely to be wrong. It now parses.
    """

    def _verdict(self, url):
        return package_utils._probe_answer_url(url)

    def test_the_plain_form_is_probed(self):
        self.assertNotEqual(
            self._verdict("https://h.test/plivo/voice/answer"), setup.REACH_VERIFIED,
            "an unreachable host reported verified, so the probe did not run",
        )

    def test_a_trailing_slash_is_still_probed(self):
        self.assertNotEqual(
            self._verdict("https://h.test/plivo/voice/answer/"), setup.REACH_VERIFIED
        )

    def test_a_query_string_is_still_probed(self):
        self.assertNotEqual(
            self._verdict("https://h.test/plivo/voice/answer?signed=1"),
            setup.REACH_VERIFIED,
        )

    def test_a_foreign_path_still_opts_out(self):
        """Nothing composed it, so there is no health route to infer."""
        self.assertEqual(
            self._verdict("https://h.test/prefix/plivo/voice/answer"),
            setup.REACH_VERIFIED,
        )

    def test_the_probe_targets_the_health_path_with_no_query(self):
        seen = []

        def _urlopen(req, timeout=None):
            seen.append(req.full_url)
            raise OSError("stop here")

        with unittest.mock.patch.object(package_utils.urllib.request, "urlopen", _urlopen):
            self._verdict("https://h.test/plivo/voice/answer?signed=1")
        self.assertEqual(seen, [f"https://h.test{setup.HEALTH_PATH}"])


class RejectedCredentialTests(unittest.TestCase):
    """Credentials Plivo rejects must block the call, not downgrade it.

    Reading the answer URL used to swallow every error and return empty, which
    is indistinguishable from having no gateway installed. So a typo in the auth
    token produced a call answered by static XML, the caller heard Plivo's demo
    recording, and the only trace was a debug line nobody sees at INFO.
    """

    def _with_status(self, code):
        def _urlopen(req, timeout=None):
            raise urllib_error.HTTPError(req.full_url, code, "nope", {}, None)

        secrets = {"PLIVO_AUTH_ID": "aid", "PLIVO_AUTH_TOKEN": "tok",
                   "PLIVO_PHONE_NUMBER": "+912269124278"}
        return (
            patch.object(package_utils.urllib.request, "urlopen", _urlopen),
            patch.object(setup, "_get_scoped_secret",
                         lambda name, default=None: secrets.get(name, default)),
        )

    def test_a_401_blocks_the_call(self):
        p1, p2 = self._with_status(401)
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable):
            package_utils.answer_for_outbound()

    def test_a_403_blocks_the_call(self):
        p1, p2 = self._with_status(403)
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable):
            package_utils.answer_for_outbound()

    def test_the_message_names_both_variables(self):
        p1, p2 = self._with_status(401)
        with p1, p2, self.assertRaises(package_utils.GatewayUnreachable) as caught:
            package_utils.answer_for_outbound()
        msg = str(caught.exception)
        self.assertIn("PLIVO_AUTH_ID", msg)
        self.assertIn("PLIVO_AUTH_TOKEN", msg)

    def test_a_server_error_does_not_block_but_warns(self):
        """A 500 is Plivo's problem and may pass on retry, so it stays optional."""
        p1, p2 = self._with_status(500)
        with p1, p2:
            self.assertIsNone(package_utils.answer_for_outbound())


class CheckDestinationIsolationTests(unittest.TestCase):
    """The gate must work without the gateway on the path.

    It reached the list through the adapter, which imports the gateway, so
    outside a Hermes install it raised ModuleNotFoundError. The tools package
    treats anything without ``plivo_block_call`` as an optional hint, so the
    gate skipped silently and the call was placed. Found against the published
    0.2.0 artifact in a bare virtualenv.
    """

    def test_the_module_does_not_import_the_adapter(self):
        source = (
            pathlib.Path(package_utils.__file__).read_text()
        )
        self.assertNotIn(
            "from .adapter import", source,
            "reaching the allowlist through the adapter drags the gateway in",
        )

    def test_an_unset_list_refuses(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop(setup.ALLOWED_DESTINATIONS_ENV, None)
            with self.assertRaises(package_utils.DestinationRefused):
                package_utils.check_destination("919448678165")

    def test_a_listed_number_passes_written_either_way(self):
        with patch.dict(os.environ, {setup.ALLOWED_DESTINATIONS_ENV: "919448678165"}):
            package_utils.check_destination("919448678165")
            package_utils.check_destination("+919448678165")

    def test_an_unlisted_number_refuses(self):
        with (
            patch.dict(os.environ, {setup.ALLOWED_DESTINATIONS_ENV: "919448678165"}),
            self.assertRaises(package_utils.DestinationRefused),
        ):
            package_utils.check_destination("14155559999")

    def test_the_refusal_is_one_the_caller_must_honour(self):
        self.assertTrue(package_utils.DestinationRefused.plivo_block_call)
