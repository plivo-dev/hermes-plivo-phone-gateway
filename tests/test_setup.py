"""Pure-helper tests for the autonomous-configuration module.

These never spawn a tunnel, never touch DNS, and never call Plivo. The
network-facing paths (quick tunnel, DNS wait, auto-wire) are exercised only
against a live account. Runs under both ``python -m unittest`` and pytest.
"""

import asyncio
import unittest
from unittest.mock import patch

from hermes_plivo_voice import setup


class NormalizeBaseTests(unittest.TestCase):
    def test_wss_url_reduces_to_https_host(self):
        n = setup._normalize_base
        self.assertEqual(
            n("wss://abc.trycloudflare.com/plivo/voice/ws"),
            "https://abc.trycloudflare.com",
        )
        self.assertEqual(n("ws://example.com:8443/x"), "https://example.com:8443")

    def test_bare_host_gains_https_scheme(self):
        self.assertEqual(setup._normalize_base("example.com"), "https://example.com")
        self.assertEqual(
            setup._normalize_base("example.com:8443"), "https://example.com:8443"
        )

    def test_a_plaintext_scheme_is_upgraded(self):
        """Left alone, an http:// base yields an http:// media stream URL."""
        n = setup._normalize_base
        self.assertEqual(n("http://example.com"), "https://example.com")
        self.assertEqual(n("http://example.com:8443/"), "https://example.com:8443")

    def test_a_bare_host_beginning_with_http_still_gains_a_scheme(self):
        n = setup._normalize_base
        self.assertEqual(n("httpx.example.com"), "https://httpx.example.com")
        self.assertEqual(n("http-relay.example.com"), "https://http-relay.example.com")

    def test_every_resolved_base_carries_the_https_scheme(self):
        for configured in (
            "example.com",
            "http://example.com",
            "https://example.com",
            "ws://example.com",
            "wss://example.com/plivo/voice/ws",
            "httpx.example.com",
        ):
            self.assertTrue(
                setup._normalize_base(configured).startswith("https://"),
                f"{configured!r} did not resolve to an https base",
            )

    def test_trailing_slash_and_whitespace_are_stripped(self):
        n = setup._normalize_base
        self.assertEqual(n("https://abc.trycloudflare.com/"), "https://abc.trycloudflare.com")
        self.assertEqual(n("  https://abc.trycloudflare.com  "), "https://abc.trycloudflare.com")
        self.assertEqual(n("example.com/"), "https://example.com")


class AppNameTests(unittest.TestCase):
    def test_app_name_is_keyed_by_digits_only_number(self):
        self.assertEqual(
            setup.app_name_for("+14155551234"), "hermes-plivo-voice-14155551234"
        )
        self.assertEqual(
            setup.app_name_for("14155551234"), "hermes-plivo-voice-14155551234"
        )

    def test_app_name_strips_all_non_digits(self):
        self.assertEqual(
            setup.app_name_for("+1 (415) 555-1234"), "hermes-plivo-voice-14155551234"
        )

    def test_prefix_constant(self):
        self.assertEqual(setup.APP_NAME_PREFIX, "hermes-plivo-voice")


class WiringConstantTests(unittest.TestCase):
    def test_paths(self):
        self.assertEqual(setup.ANSWER_PATH, "/plivo/voice/answer")
        self.assertEqual(setup.WS_PATH, "/plivo/voice/ws")
        self.assertEqual(setup.HEALTH_PATH, "/plivo/voice/health")

    def test_every_served_route_is_namespaced(self):
        """A route at the URL root is served on the public tunnel too."""
        import inspect

        from hermes_plivo_voice import adapter

        source = inspect.getsource(adapter.PlivoVoiceAdapter.connect)
        for bad in ('add_get("/', "add_post(\"/"):
            self.assertNotIn(bad, source, "a route is registered outside /plivo/voice/")


class TunnelUrlRegexTests(unittest.TestCase):
    def test_matches_assigned_trycloudflare_url(self):
        line = "2026-08-18 INF +  https://blue-fox-example.trycloudflare.com  +"
        m = setup._TUNNEL_URL_RE.search(line)
        self.assertIsNotNone(m)
        self.assertEqual(m.group(0), "https://blue-fox-example.trycloudflare.com")

    def test_rejects_other_hosts(self):
        self.assertIsNone(setup._TUNNEL_URL_RE.search("https://evil.example.com"))
        self.assertIsNone(setup._TUNNEL_URL_RE.search("no url here"))


if __name__ == "__main__":
    unittest.main()


class PlaceCallTests(unittest.TestCase):
    """Outbound is the same conversation, reached from the other direction.

    place_call rings a number and points Plivo at the answer webhook that
    already serves inbound calls, so an answered leg joins the identical media
    stream, endpointer and turn loop. Nothing downstream needs to know which
    way the call was started.
    """

    def _post(self, *, status=201, body='{"request_uuid": "rq-1"}', boom=None,
              **kwargs):
        sent = {}

        class _Resp:
            def __init__(self):
                self.status = status

            async def text(self):
                return body

            async def json(self):
                import json
                return json.loads(body)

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

            def post(self, url, json=None):
                if boom:
                    raise boom
                sent["url"] = url
                sent["json"] = json
                return _Resp()

        import aiohttp
        with (
            patch.object(aiohttp, "ClientSession", _Session),
            patch.object(setup, "_get_scoped_secret",
                         lambda name, default=None: {
                             "PLIVO_AUTH_ID": "aid",
                             "PLIVO_AUTH_TOKEN": "tok",
                             "PLIVO_PHONE_NUMBER": "+912269124278",
                         }.get(name, default)),
        ):
            got = asyncio.run(setup.place_call(
                kwargs.pop("to", "+919448678165"),
                kwargs.pop("answer_url", "https://t.test/plivo/voice/answer"),
                **kwargs,
            ))
        return got, sent

    def test_it_points_plivo_at_our_own_answer_webhook(self):
        got, sent = self._post()
        self.assertEqual(got, "rq-1")
        self.assertEqual(sent["json"]["answer_url"],
                         "https://t.test/plivo/voice/answer")
        self.assertEqual(sent["json"]["answer_method"], "POST")

    def test_the_plus_is_stripped_because_plivo_rejects_it(self):
        _got, sent = self._post(to="+919448678165")
        self.assertEqual(sent["json"]["to"], "919448678165")
        self.assertEqual(sent["json"]["from"], "912269124278")

    def test_an_explicit_source_number_wins_over_the_configured_one(self):
        _got, sent = self._post(from_number="+14155550100")
        self.assertEqual(sent["json"]["from"], "14155550100")

    def test_a_refusal_returns_none_rather_than_raising(self):
        """No route to the destination is a normal answer, not an exception."""
        got, _sent = self._post(status=400, body='{"error": "no route"}')
        self.assertIsNone(got)

    def test_a_network_failure_returns_none(self):
        got, _sent = self._post(boom=OSError("connection reset"))
        self.assertIsNone(got)

    def test_it_refuses_without_a_destination(self):
        got, sent = self._post(to="")
        self.assertIsNone(got)
        self.assertEqual(sent, {}, "called Plivo with no destination")


class ReachableToolsTests(unittest.TestCase):
    """What a caller can reach, and whether any of it cannot work.

    platform_toolsets is looked up by the platform's exact name. An entry under
    a neighbouring key does not apply and produces no error, so voice ran
    unrestricted while an entry under 'plivo' looked like it was in force. That
    misreading was reported as the operator's configuration when it was not.
    """

    def _report(self, *, entries, web_ok, platform="plivo_voice"):
        logs = []

        class _Cfg:
            @staticmethod
            def read_raw_config():
                return {"platform_toolsets": entries}

        class _Web:
            """Stands in for the resolved-backend probe, not the offer gate.

            The real gate (check_web_api_key) answered True here while the
            resolved backend was unavailable, which is why this stubs the
            resolution instead.
            """

            @staticmethod
            def _get_search_backend():
                return "firecrawl"

            @staticmethod
            def _get_extract_backend():
                return "firecrawl"

            @staticmethod
            def _is_backend_available(_name):
                return web_ok

        import sys
        with (
            patch.dict(sys.modules, {"hermes_cli.config": _Cfg,
                                     "tools.web_tools": _Web}),
            patch.object(setup.logger, "info",
                         lambda m, *a: logs.append(("info", m % a if a else m))),
            patch.object(setup.logger, "warning",
                         lambda m, *a: logs.append(("warning", m % a if a else m))),
        ):
            setup.check_reachable_tools(platform)
        return logs

    def test_an_entry_under_another_platform_does_not_apply(self):
        logs = self._report(entries={"plivo": ["memory", "cronjob", "web"]},
                            web_ok=True)
        self.assertIn("no plivo_voice entry", logs[0][1])
        self.assertIn("every toolset except the disabled ones", logs[0][1])

    def test_its_own_entry_is_named_back(self):
        logs = self._report(entries={"plivo_voice": ["memory", "cronjob"]},
                            web_ok=True)
        self.assertIn("memory, cronjob", logs[0][1])
        self.assertEqual([m for lvl, m in logs if lvl == "warning"], [])

    def test_unrestricted_plus_no_web_backend_is_warned(self):
        """The measured trap: a reachable web tool that can never succeed."""
        logs = self._report(entries={}, web_ok=False)
        warnings = [m for lvl, m in logs if lvl == "warning"]
        self.assertTrue(warnings, "a reachable but unusable web tool went unreported")
        self.assertIn("the backend each would use is unavailable", warnings[0])
        self.assertIn("firecrawl", warnings[0], "the warning must name the backend")

    def test_web_left_out_of_the_entry_is_not_warned_about(self):
        logs = self._report(entries={"plivo_voice": ["memory", "cronjob"]},
                            web_ok=False)
        self.assertEqual([m for lvl, m in logs if lvl == "warning"], [],
                         "warned about a toolset the caller cannot reach")

    def test_web_named_in_the_entry_with_no_backend_is_warned(self):
        logs = self._report(entries={"plivo_voice": ["web"]}, web_ok=False)
        self.assertTrue([m for lvl, m in logs if lvl == "warning"])

    def test_a_working_backend_is_not_warned_about(self):
        logs = self._report(entries={}, web_ok=True)
        self.assertEqual([m for lvl, m in logs if lvl == "warning"], [])

    def test_hermes_internals_being_absent_is_not_fatal(self):
        """This runs during connect(), so it must never break startup."""
        import sys
        with patch.dict(sys.modules, {"hermes_cli.config": None}):
            setup.check_reachable_tools("plivo_voice")  # must not raise


class WebBackendProbeTests(unittest.TestCase):
    """Ask whether the backend a call will use works, not whether any provider does.

    check_web_api_key() walks the provider registry and answers True whenever
    anything is available, which is what decides whether the tools are offered
    to the model at all. The dispatcher then resolves one specific backend and
    uses it even when that one is unusable. Measured on this install the gate
    said True while the resolved backend was firecrawl with no credentials, so a
    check built on the gate stays silent on exactly the case worth warning about.
    """

    def _probe(self, *, search, extract, available):
        class _Web:
            @staticmethod
            def _get_search_backend():
                return search

            @staticmethod
            def _get_extract_backend():
                return extract

            @staticmethod
            def _is_backend_available(name):
                return available.get(name, False)

        import sys
        with patch.dict(sys.modules, {"tools.web_tools": _Web}):
            return setup._unusable_web_backends()

    def test_the_measured_case_is_reported(self):
        got = self._probe(search="firecrawl", extract="firecrawl",
                          available={"xai": True})
        self.assertEqual(got, ["search via firecrawl", "extract via firecrawl"])

    def test_a_working_backend_reports_nothing(self):
        got = self._probe(search="ddgs", extract="ddgs", available={"ddgs": True})
        self.assertEqual(got, [])

    def test_each_capability_is_asked_separately(self):
        """Search can work while extract cannot, which is the ddgs situation."""
        got = self._probe(search="ddgs", extract="firecrawl",
                          available={"ddgs": True})
        self.assertEqual(got, ["extract via firecrawl"])


class UnwireTests(unittest.TestCase):
    """Provisioning has no counterpart, so uninstalling leaves Plivo pointing here.

    That is not hypothetical. A sibling plugin's leftover application held the
    number after its package was removed, every call reached an application with
    no answer URL, and this plugin then refused to take the number back because
    it had not created that application.
    """

    NUMBER = "912269124278"

    def _session(self, *, app_exists=True, number_on_ours=True):
        posts = []
        ours = setup.app_name_for(self.NUMBER)
        apps = [{"app_name": ours, "app_id": "111"}] if app_exists else []
        held = "/v1/Account/x/Application/111/" if number_on_ours else \
               "/v1/Account/x/Application/999/"

        class _Resp:
            def __init__(self, payload=None, status=200):
                self._p = payload or {}
                self.status = status

            async def json(self):
                return self._p

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        class _Session:
            def get(self, url, **kw):
                if "/Application/" in url:
                    return _Resp({"objects": apps})
                return _Resp({"application": held})

            def post(self, url, json=None, **kw):
                posts.append((url, json))
                return _Resp()

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

        return _Session(), posts

    def _run(self, session):
        import aiohttp
        secrets = {"PLIVO_AUTH_ID": "aid", "PLIVO_AUTH_TOKEN": "tok",
                   "PLIVO_PHONE_NUMBER": "+" + self.NUMBER}
        with (
            patch.object(setup, "_get_scoped_secret",
                         lambda n, d=None: secrets.get(n, d)),
            patch.object(aiohttp, "ClientSession", lambda **kw: session),
        ):
            return asyncio.run(setup.unwire())

    def test_it_detaches_the_number_and_clears_the_answer_url(self):
        session, posts = self._session()
        self.assertTrue(self._run(session))
        self.assertTrue(any("/Number/" in u and j == {"app_id": ""} for u, j in posts))
        self.assertTrue(any("/Application/" in u and j == {"answer_url": ""}
                            for u, j in posts))

    def test_a_number_held_elsewhere_is_left_alone(self):
        """Detaching someone else's wiring would break whatever it serves."""
        session, posts = self._session(number_on_ours=False)
        self.assertTrue(self._run(session))
        self.assertFalse(any("/Number/" in u for u, _ in posts))

    def test_no_application_of_ours_is_a_no_op(self):
        session, posts = self._session(app_exists=False)
        self.assertTrue(self._run(session))
        self.assertEqual(posts, [])

    def test_it_refuses_without_credentials(self):
        with patch.object(setup, "_get_scoped_secret", lambda n, d=None: ""):
            self.assertFalse(asyncio.run(setup.unwire()))
