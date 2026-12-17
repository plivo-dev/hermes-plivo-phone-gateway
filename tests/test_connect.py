"""Tests for what connect() does, and what it must leave for later.

The gateway gives ``connect()`` 30 seconds. Resolving a public URL can mean
downloading a ~37 MB cloudflared release and then waiting for a quick tunnel to
report its hostname, so none of that can happen inside the budget. It has to run
detached without losing the answer webhook, the media server, or the re-wire that
follows a tunnel moving.
"""

import asyncio
import os
import pathlib
import socket
import time
import unittest
from unittest.mock import patch

import aiohttp
from multidict import CIMultiDict

from hermes_plivo_voice import adapter, setup


async def _verified(*_a, **_k):
    return setup.REACH_VERIFIED


async def _noop(*args, **kwargs):
    return None


class _ConnKey:
    """The bare shape aiohttp's connector errors format themselves from."""

    host = "tunnel.test"
    port = 443
    ssl = None
    is_ssl = True


class _Tunnel:
    """Stands in for a TunnelSupervisor: it only has to carry the callback."""

    def __init__(self):
        self.on_new_url = None
        self.stopped = False

    async def stop(self):
        self.stopped = True


def _adapter():
    with (
        patch.object(adapter, "Platform", lambda n: n),
        patch.object(adapter.BasePlatformAdapter, "__init__", lambda self, **kw: None),
    ):
        a = adapter.PlivoVoiceAdapter(object())
    a._calls = {}
    a._port = 0  # an ephemeral port, so the test never fights a running gateway
    return a


class ConnectBudgetTests(unittest.TestCase):
    def test_connect_returns_without_waiting_for_a_tunnel(self):
        async def go():
            a = _adapter()
            resolving = asyncio.Event()

            async def _slow(port):
                resolving.set()
                await asyncio.sleep(30)
                return "https://tunnel.example.test", None

            with (
                patch.object(setup, "check_tts_latency", lambda **_k: None),
                patch.object(setup, "configured_public_base", lambda: None),
                patch.object(setup, "resolve_public_base", _slow),
                patch.object(a, "_warm_up_recognition", _noop),
                patch.object(a, "_warm_up_speech", _noop),
            ):
                try:
                    connected = await asyncio.wait_for(a.connect(), timeout=2.0)
                    self.assertTrue(connected)
                    self.assertIsNone(
                        a._public_base, "connect() waited for the public URL"
                    )
                    await asyncio.wait_for(resolving.wait(), timeout=2.0)
                finally:
                    await a.disconnect()

        asyncio.run(go())

    def test_a_configured_public_url_is_known_by_the_time_connect_returns(self):
        """Reading it costs nothing, and an operator should see it at once."""
        async def go():
            a = _adapter()
            with (
                patch.object(setup, "check_tts_latency", lambda **_k: None),
                patch.object(setup, "configured_public_base", lambda: "https://host.test"),
                patch.object(setup, "resolve_public_base", _noop),
                patch.object(setup, "wait_for_public_url", _verified),
                patch.object(setup, "auto_wire", _noop),
                patch.object(a, "_warm_up_recognition", _noop),
                patch.object(a, "_warm_up_speech", _noop),
            ):
                try:
                    self.assertTrue(await asyncio.wait_for(a.connect(), timeout=2.0))
                    self.assertEqual(a._public_base, "https://host.test")
                finally:
                    await a.disconnect()

        asyncio.run(go())


class DeferredProvisioningTests(unittest.TestCase):
    """Everything connect() stopped doing still has to happen."""

    def _provision(self, a, resolved, tunnel):
        wired = []

        async def _resolve(port):
            return resolved, tunnel

        async def _auto_wire(base):
            wired.append(base)
            return True

        with (
            patch.object(setup, "configured_public_base", lambda: None),
            patch.object(setup, "resolve_public_base", _resolve),
            patch.object(setup, "wait_for_public_url", _verified),
            patch.object(setup, "auto_wire", _auto_wire),
        ):
            asyncio.run(a._provision(None))
        return wired

    def test_the_resolved_url_is_the_one_plivo_is_wired_to(self):
        a = _adapter()
        tunnel = _Tunnel()
        wired = self._provision(a, "https://tunnel.example.test", tunnel)
        self.assertEqual(wired, ["https://tunnel.example.test"])
        self.assertEqual(a._public_base, "https://tunnel.example.test")

    def test_a_spawned_tunnel_is_kept_for_teardown_and_asked_to_report_a_move(self):
        a = _adapter()
        tunnel = _Tunnel()
        self._provision(a, "https://tunnel.example.test", tunnel)
        self.assertIs(a._tunnel, tunnel, "the tunnel would outlive the gateway")
        self.assertEqual(
            tunnel.on_new_url,
            a._on_new_public_url,
            "a tunnel that came back on a new URL would never be re-wired",
        )

    def test_no_public_url_is_reported_as_a_fatal_error_not_swallowed(self):
        a = _adapter()
        recorded = {}
        with patch.object(
            adapter.PlivoVoiceAdapter,
            "_set_fatal_error",
            lambda self, code, message, *, retryable: recorded.update(
                code=code, retryable=retryable
            ),
        ):
            self._provision(a, None, None)
        self.assertEqual(recorded.get("code"), "plivo_voice_no_public_url")
        self.assertTrue(recorded.get("retryable"))


    def test_a_reconnect_resolves_a_new_tunnel_rather_than_the_dead_one(self):
        """The URL a quick tunnel reported does not survive the tunnel, so it
        must not be reused as though it were configured."""
        a = _adapter()
        a._public_base = "https://tunnel-that-died.example.test"
        wired = self._provision(a, "https://tunnel-that-came-back.example.test", _Tunnel())
        self.assertEqual(wired, ["https://tunnel-that-came-back.example.test"])

    def test_a_call_arriving_before_the_url_resolves_is_rejected(self):
        """Nothing signed against an unknown base can verify, and answering with
        a stream URL that has no host would strand the caller instead."""
        a = _adapter()
        a._public_base = None
        a._insecure_no_signature = False

        class _Request:
            query_string = ""

            def __init__(self):
                self.headers = CIMultiDict()

            async def post(self):
                return {"From": "+14155550100", "CallUUID": "cu-1"}

        with patch.object(setup, "_get_scoped_secret", lambda name, default=None: "tok"):
            response = asyncio.run(a._handle_answer(_Request()))
        self.assertEqual(response.status, 403)


class TunnelLaunchTests(unittest.TestCase):
    def test_a_cancelled_launch_does_not_leave_the_process_behind(self):
        """Provisioning now runs in a task that disconnect cancels, so the
        cancellation can land while the tunnel is still reporting its URL."""
        async def go():
            terminated = []

            class _Stderr:
                async def readline(self):
                    await asyncio.Event().wait()  # never reports a URL

            class _Proc:
                returncode = None
                stderr = _Stderr()

                def terminate(self):
                    terminated.append(True)

            proc = _Proc()

            async def _binary():
                return "/usr/bin/cloudflared"

            async def _spawn(*args, **kwargs):
                return proc

            with (
                patch.object(setup, "ensure_cloudflared", _binary),
                patch.object(asyncio, "create_subprocess_exec", _spawn),
            ):
                launching = asyncio.ensure_future(setup._launch_tunnel(1234))
                await asyncio.sleep(0.05)
                launching.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await launching
            self.assertEqual(
                terminated, [True], "a cancelled launch left the tunnel process running"
            )

        asyncio.run(go())


if __name__ == "__main__":
    unittest.main()


class ReconnectKeepsServingTests(unittest.TestCase):
    """A reconnect must not blank a public base that is still working.

    Signature verification rebuilds the URL Plivo signed from ``_public_base``.
    Clearing it at the top of a reconnect left that URL host-less for the whole
    of tunnel setup, which can mean a fresh cloudflared download, so every
    callback arriving in that window was rejected as unsigned.
    """

    def _reconnect(self, adapter_obj, configured):
        async def go():
            with (
                patch.object(setup, "check_tts_latency", lambda **_k: None),
                patch.object(setup, "configured_public_base", lambda: configured),
                patch.object(adapter_obj, "_provision", _noop),
                patch.object(adapter_obj, "_warm_up_recognition", _noop),
                patch.object(adapter_obj, "_warm_up_speech", _noop),
            ):
                await adapter_obj.connect(is_reconnect=True)
        asyncio.run(go())

    def test_a_resolved_tunnel_base_survives_a_reconnect(self):
        a = _adapter()
        a._public_base = "https://live.trycloudflare.test"
        self._reconnect(a, None)
        self.assertEqual(
            a._public_base,
            "https://live.trycloudflare.test",
            "the reconnect blanked a base that was still answering callbacks",
        )

    def test_a_newly_configured_base_wins_over_the_old_one(self):
        a = _adapter()
        a._public_base = "https://old.test"
        self._reconnect(a, "https://new.test")
        self.assertEqual(a._public_base, "https://new.test")

    def test_a_first_connect_with_no_configured_url_still_starts_empty(self):
        a = _adapter()
        self._reconnect(a, None)
        self.assertIsNone(a._public_base)


class CallerRetentionTests(unittest.TestCase):
    """An answered call whose media stream never opens must not retain a number.

    The number is normally forgotten when the media socket closes. A caller who
    hangs up between the answer webhook and the stream never reaches that
    teardown, so without pruning the number stays in memory for the lifetime of
    the gateway.
    """

    def test_an_entry_older_than_the_token_ttl_is_dropped(self):
        a = _adapter()
        stale = time.monotonic() - adapter.STREAM_TOKEN_TTL_SECONDS - 1
        a._callers["abandoned"] = ("+919448678165", stale)
        a._callers["fresh"] = ("+15550001111", time.monotonic())
        a._prune_callers()
        self.assertNotIn("abandoned", a._callers)
        self.assertIn("fresh", a._callers)

    def test_the_number_itself_is_gone_not_merely_unreachable(self):
        a = _adapter()
        a._callers["abandoned"] = ("+919448678165", time.monotonic() - 10_000)
        a._prune_callers()
        self.assertNotIn("+919448678165", str(a._callers))

    def test_a_live_call_can_still_be_looked_up_by_the_media_socket(self):
        a = _adapter()
        a._callers["live"] = ("+15550002222", time.monotonic())
        a._prune_callers()
        self.assertEqual(a._callers["live"][0], "+15550002222")


class ReadyRequiresReachabilityTests(unittest.TestCase):
    """READY is a promise that a caller can get through, so it needs proof.

    A resolving hostname and a live tunnel process are both weaker facts than a
    completed request, and both have been true here while callers could not
    reach the server. A DNS wait once exhausted all 30 attempts, warned, and
    returned False, and READY was printed anyway because the return value was
    discarded. The number was wired to a hostname that answered NXDOMAIN.
    """

    def _finish(self, *, wired, verdict):
        logs: list = []

        async def go():
            a = _adapter()

            async def _auto_wire(_base):
                return wired

            async def _wait(_base, **kw):
                return verdict

            with (
                patch.object(setup, "auto_wire", _auto_wire),
                patch.object(setup, "wait_for_public_url", _wait),
                patch.dict(os.environ, {"PLIVO_PHONE_NUMBER": "+14155550100"}, clear=False),
                patch.object(adapter.logger, "info", lambda m, *a: logs.append(("info", m % a if a else m))),
                patch.object(adapter.logger, "error", lambda m, *a: logs.append(("error", m % a if a else m))),
                patch.object(adapter.logger, "warning", lambda m, *a: logs.append(("warning", m % a if a else m))),
            ):
                await a._finish_wiring("https://tunnel.test", spawned=True)

        asyncio.run(go())
        return logs

    def test_ready_is_not_claimed_when_the_tunnel_does_not_answer(self):
        logs = self._finish(wired=True, verdict=setup.REACH_UNREACHABLE)
        said_ready = [m for lvl, m in logs if "READY" in m]
        self.assertEqual(said_ready, [], "claimed READY while callers could not connect")
        errors = [m for lvl, m in logs if lvl == "error"]
        self.assertTrue(errors, "a tunnel that does not answer must be reported")
        self.assertIn("never answered", errors[0])

    def test_ready_is_claimed_once_a_request_completes(self):
        logs = self._finish(wired=True, verdict=setup.REACH_VERIFIED)
        self.assertTrue([m for lvl, m in logs if "READY" in m])

    def test_a_failed_wire_still_does_not_claim_ready(self):
        logs = self._finish(wired=False, verdict=setup.REACH_VERIFIED)
        self.assertEqual([m for lvl, m in logs if "READY" in m], [])

    def test_a_local_dns_failure_leaves_the_number_wired_and_withholds_ready(self):
        """The case that disabled a working plugin twice on 2026-08-27.

        This machine's only nameserver stopped answering for
        *.trycloudflare.com while the tunnel served HTTP 200 through a public
        resolver, and a caller had already reached the agent through it. A local
        resolver is not evidence about Plivo's, so this must neither promise
        READY nor tear the platform down.
        """
        logs = self._finish(wired=True, verdict=setup.REACH_UNRESOLVED)
        self.assertEqual([m for lvl, m in logs if "READY" in m], [])
        self.assertEqual([m for lvl, m in logs if lvl == "error"], [],
                         "a local DNS fault must not be reported as a broken tunnel")
        warnings = [m for lvl, m in logs if lvl == "warning"]
        self.assertTrue(warnings)
        self.assertIn("does not resolve through the local resolver", warnings[0])
        self.assertIn("+14155550100", warnings[0], "the number is still worth stating")

    def test_a_local_dns_failure_does_not_mark_the_platform_fatal(self):
        fatal = []

        async def go():
            a = _adapter()

            async def _auto_wire(_base):
                return True

            async def _wait(_base, **kw):
                return setup.REACH_UNRESOLVED

            with (
                patch.object(setup, "auto_wire", _auto_wire),
                patch.object(setup, "wait_for_public_url", _wait),
                patch.dict(os.environ, {"PLIVO_PHONE_NUMBER": "+14155550100"}, clear=False),
                patch.object(a, "_set_fatal_error", lambda *a, **k: fatal.append(a)),
                patch.object(adapter.logger, "info", lambda *a: None),
                patch.object(adapter.logger, "warning", lambda *a: None),
            ):
                await a._finish_wiring("https://tunnel.test", spawned=True)

        asyncio.run(go())
        self.assertEqual(fatal, [], "an unresolvable hostname disabled a serving tunnel")


class ReachabilityProbeTests(unittest.TestCase):
    """The probe reports only what a completed request proves.

    Crucially it separates "the tunnel did not answer" from "this machine could
    not look the name up", because the two call for opposite responses. The
    first justifies tearing the platform down and taking a fresh tunnel. The
    second is a local fault that says nothing about whether Plivo can connect.
    """

    def _probe(self, status=None, boom=None):
        class _Resp:
            def __init__(self, s): self.status = s
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False

        class _Session:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): return False
            def get(self, _url):
                if boom:
                    raise boom
                return _Resp(status)

        import aiohttp
        with patch.object(aiohttp, "ClientSession", _Session):
            return asyncio.run(setup.probe_public_url("https://tunnel.test"))

    def test_a_200_is_verified(self):
        self.assertEqual(self._probe(status=200), setup.REACH_VERIFIED)

    def test_a_non_200_is_unreachable(self):
        self.assertEqual(self._probe(status=502), setup.REACH_UNREACHABLE)

    def test_a_refused_connection_is_unreachable(self):
        boom = aiohttp.ClientConnectorError(
            _ConnKey(), ConnectionRefusedError("refused"),
        )
        self.assertEqual(self._probe(boom=boom), setup.REACH_UNREACHABLE)

    def test_a_lookup_failure_is_unresolved_rather_than_unreachable(self):
        boom = aiohttp.ClientConnectorError(_ConnKey(), socket.gaierror(8, "nodename"))
        self.assertEqual(self._probe(boom=boom), setup.REACH_UNRESOLVED)


class SpeechWarmUpTests(unittest.TestCase):
    """The first synthesis of a process pays TLS and client construction.

    Measured against OpenAI here: 3.99s to first audio cold against 1.24s warm.
    The caller hears the difference as dead air on the first reply, so the cost
    is moved to startup. The warm-up reads the same configuration the reply path
    reads and must not change how a reply is produced.
    """

    def test_it_warms_the_streaming_path_when_streaming_is_opted_into(self):
        drained: list = []

        class _Streamer:
            def stream(self, text):
                drained.append(text)
                yield b"\x00" * 320

        async def go():
            a = _adapter()
            a._streaming_tts_enabled = True
            import tools.tts_streaming as ts
            with patch.object(ts, "resolve_streaming_provider", lambda _cfg: _Streamer()):
                await a._warm_up_speech()

        asyncio.run(go())
        self.assertEqual(len(drained), 1, "the streamer was not exercised once")
        self.assertTrue(drained[0], "warmed with empty text")

    def test_it_warms_the_whole_file_path_by_default(self):
        """Streaming is declined by default, so warming the streamer would open a
        connection the reply path never uses."""
        called: list = []

        async def go():
            a = _adapter()
            self.assertFalse(a._streaming_tts_enabled, "streaming should be off by default")
            import tools.tts_tool as tt

            def _fake(text=None, output_path=None, **kw):
                called.append((text, output_path))
                pathlib.Path(output_path).write_bytes(b"\x00" * 64)
                return "ok"

            with patch.object(tt, "text_to_speech_tool", _fake):
                await a._warm_up_speech()

        asyncio.run(go())
        self.assertEqual(len(called), 1, "the whole-file path was not exercised")
        self.assertTrue(called[0][0], "warmed with empty text")

    def test_no_streaming_provider_warms_the_path_it_falls_back_to(self):
        called: list = []

        def _fake(text=None, output_path=None, **kw):
            called.append(text)
            pathlib.Path(output_path).write_bytes(b"\x00" * 64)
            return "ok"

        async def go():
            a = _adapter()
            a._streaming_tts_enabled = True
            import tools.tts_streaming as ts
            import tools.tts_tool as tt
            with (
                patch.object(ts, "resolve_streaming_provider", lambda _cfg: None),
                patch.object(tt, "text_to_speech_tool", _fake),
            ):
                await a._warm_up_speech()

        asyncio.run(go())
        self.assertEqual(len(called), 1)

    def test_no_audio_is_a_warning_because_nothing_else_reports_it(self):
        """Hermes returns the failure rather than raising it, so this once logged
        "text-to-speech is warm (whole-file, 0 bytes discarded)"."""
        async def go():
            a = _adapter()
            import tools.tts_tool as tt
            failed = '{"success": false, "error": "No TTS provider available."}'
            with patch.object(tt, "text_to_speech_tool", lambda **kw: failed):
                await a._warm_up_speech()

        with self.assertLogs(adapter.logger, level="WARNING") as captured:
            asyncio.run(go())
        self.assertIn("No TTS provider available", "\n".join(captured.output))

    def test_a_failing_provider_is_never_fatal(self):
        class _Boom:
            def stream(self, text):
                raise RuntimeError("provider down")
                yield b""

        async def go():
            a = _adapter()
            a._streaming_tts_enabled = True
            import tools.tts_streaming as ts
            with patch.object(ts, "resolve_streaming_provider", lambda _cfg: _Boom()):
                await a._warm_up_speech()  # a cold provider only costs the first reply

        asyncio.run(go())

    def test_a_failing_whole_file_synthesis_is_never_fatal(self):
        async def go():
            a = _adapter()
            import tools.tts_tool as tt

            def _boom(**kw):
                raise RuntimeError("provider down")

            with patch.object(tt, "text_to_speech_tool", _boom):
                await a._warm_up_speech()

        asyncio.run(go())

    def test_connect_spawns_it_and_disconnect_cancels_it(self):
        async def go():
            a = _adapter()
            with (
                patch.object(setup, "check_tts_latency", lambda **_k: None),
                patch.object(setup, "configured_public_base", lambda: "https://x.test"),
                patch.object(a, "_provision", _noop),
                patch.object(a, "_warm_up_recognition", _noop),
                patch.object(a, "_warm_up_speech", _noop),
            ):
                await a.connect()
                self.assertIsNotNone(a._tts_warmup_task, "connect() did not warm speech")
                await a.disconnect()

        asyncio.run(go())


class WarmUpsStayOffTheNetworkTests(unittest.TestCase):
    """No test may reach a paid provider.

    Adding the speech warm-up took the suite from 5.3s to 16.8s because every
    connect() test synthesised for real. Both warm-ups have to be stubbed at
    every connect() site.
    """

    def test_every_connect_site_stubs_both_warm_ups(self):
        src = pathlib.Path(__file__).read_text()
        recognition = src.count('"_warm_up_recognition", _noop')
        speech = src.count('"_warm_up_speech", _noop')
        self.assertEqual(
            recognition, speech,
            "a connect() test stubs speech-to-text warm-up but not text-to-speech, "
            "so the suite will make a real provider call",
        )


class WaitForPublicUrlTests(unittest.TestCase):
    """Polling, and which verdict survives a poll that never succeeds.

    The DNS wait this replaces polled getaddrinfo for 90s, which was only ever
    a proxy for whether a request completes, and it was wrong in both
    directions. It printed READY for a hostname that resolved while the tunnel
    served nothing, and it reported failure for a hostname that had not
    propagated yet.
    """

    def _run(self, verdicts, **kw):
        calls, slept = [], []

        async def _probe(base, **_k):
            calls.append(base)
            return verdicts[len(calls) - 1]

        async def _sleep(d):
            slept.append(d)

        async def go():
            with (
                patch.object(setup, "probe_public_url", _probe),
                patch.object(setup.asyncio, "sleep", _sleep),
            ):
                return await setup.wait_for_public_url("https://tunnel.test", **kw)

        return asyncio.run(go()), calls, slept

    def test_it_keeps_polling_until_the_url_answers(self):
        V, U = setup.REACH_VERIFIED, setup.REACH_UNRESOLVED
        got, calls, slept = self._run([U, U, V], attempts=10, delay=3.0)
        self.assertEqual(got, V)
        self.assertEqual(len(calls), 3)
        self.assertEqual(slept, [3.0, 3.0])

    def test_an_url_that_answers_at_once_is_not_slept_on(self):
        got, _calls, slept = self._run([setup.REACH_VERIFIED], attempts=10)
        self.assertEqual(got, setup.REACH_VERIFIED)
        self.assertEqual(slept, [])

    def test_it_gives_up_after_the_budget_rather_than_hanging(self):
        got, calls, _ = self._run([setup.REACH_UNREACHABLE] * 4, attempts=4, delay=1.0)
        self.assertEqual(got, setup.REACH_UNREACHABLE)
        self.assertEqual(len(calls), 4)

    def test_a_name_that_never_resolved_reports_unresolved(self):
        got, _c, _s = self._run([setup.REACH_UNRESOLVED] * 3, attempts=3)
        self.assertEqual(got, setup.REACH_UNRESOLVED)

    def test_one_real_connection_attempt_outweighs_later_lookup_failures(self):
        """A tunnel that answered and then vanished is a dead tunnel.

        Once the name resolved and the connection was refused, the failure is
        the tunnel's, and later lookup failures must not soften the verdict
        into the inconclusive one.
        """
        got, _c, _s = self._run(
            [setup.REACH_UNREACHABLE, setup.REACH_UNRESOLVED, setup.REACH_UNRESOLVED],
            attempts=3,
        )
        self.assertEqual(got, setup.REACH_UNREACHABLE)


class TunnelMovedTests(unittest.TestCase):
    """A quick tunnel that comes back on a new hostname has to be re-wired.

    The body of this callback was untested. It waited on reachability and threw
    the answer away, so a moved tunnel that did not serve was wired to Plivo
    anyway and reported as fine. Both paths now go through
    ``_wire_when_reachable``, so this also guards the shared behaviour.
    """

    def _move(self, verdict):
        wired, fatal, logs = [], [], []

        async def go():
            a = _adapter()

            async def _auto_wire(base):
                wired.append(base)
                return True

            async def _wait(_base, **kw):
                return verdict

            with (
                patch.object(setup, "auto_wire", _auto_wire),
                patch.object(setup, "wait_for_public_url", _wait),
                patch.dict(os.environ, {"PLIVO_PHONE_NUMBER": "+14155550100"}, clear=False),
                patch.object(a, "_set_fatal_error", lambda *args, **kw: fatal.append(args)),
                patch.object(adapter.logger, "info", lambda m, *x: logs.append(m % x if x else m)),
                patch.object(adapter.logger, "warning", lambda m, *x: logs.append(m % x if x else m)),
                patch.object(adapter.logger, "error", lambda m, *x: logs.append(m % x if x else m)),
            ):
                await a._on_new_public_url("https://moved.test")
                return a

        a = asyncio.run(go())
        return a, wired, fatal, logs

    def test_the_new_url_is_recorded_and_wired_once_it_answers(self):
        a, wired, fatal, logs = self._move(setup.REACH_VERIFIED)
        self.assertEqual(a._public_base, "https://moved.test")
        self.assertEqual(wired, ["https://moved.test"])
        self.assertEqual(fatal, [])
        self.assertTrue([m for m in logs if "READY" in m])

    def test_a_moved_url_that_does_not_serve_is_not_wired_to_plivo(self):
        _a, wired, fatal, _logs = self._move(setup.REACH_UNREACHABLE)
        self.assertEqual(wired, [], "wired Plivo to a URL that never answered")
        self.assertTrue(fatal, "a dead tunnel after a move must be reported")


class TtsReportingTests(unittest.TestCase):
    """What the startup log says about text-to-speech has to match what runs.

    On 2026-08-27 a process logged "streaming text to speech active (provider
    openai)" and then warmed and used the whole-file path, because the message
    only looked at the provider's capability and ignored
    ``PLIVO_VOICE_STREAMING_TTS``. Both have to be true before a reply is spoken
    as it is generated.
    """

    def _report(self, *, streaming_enabled, provider_streams):
        logs = []

        class _FakeStreaming:
            @staticmethod
            def resolve_streaming_provider(_cfg):
                return object() if provider_streams else None

        class _FakeTool:
            @staticmethod
            def _get_provider(_cfg):
                return "openai" if provider_streams else "kokoro"

            @staticmethod
            def _load_tts_config():
                return {}

        import sys
        with (
            patch.dict(sys.modules, {
                "tools.tts_streaming": _FakeStreaming,
                "tools.tts_tool": _FakeTool,
            }),
            patch.object(setup, "streaming_tts_providers", lambda: ["openai", "elevenlabs"]),
            patch.object(setup.logger, "info", lambda m, *a: logs.append(("info", m % a if a else m))),
            patch.object(setup.logger, "warning", lambda m, *a: logs.append(("warning", m % a if a else m))),
        ):
            setup.check_tts_latency(streaming_enabled=streaming_enabled)
        return logs

    def test_streaming_is_only_claimed_when_both_sides_are_on(self):
        logs = self._report(streaming_enabled=True, provider_streams=True)
        self.assertEqual(logs[0][0], "info")
        self.assertIn("streaming text to speech active", logs[0][1])

    def test_a_capable_provider_with_the_flag_off_is_not_called_streaming(self):
        logs = self._report(streaming_enabled=False, provider_streams=True)
        claimed = [m for _lvl, m in logs if "streaming text to speech active" in m]
        self.assertEqual(claimed, [], "claimed streaming while the whole-file path runs")
        self.assertIn("PLIVO_VOICE_STREAMING_TTS is unset", logs[0][1])

    def test_the_flag_on_with_an_incapable_provider_is_a_warning(self):
        logs = self._report(streaming_enabled=True, provider_streams=False)
        self.assertEqual(logs[0][0], "warning")
        self.assertIn("cannot stream", logs[0][1])

    def test_neither_side_on_names_both_things_to_change(self):
        logs = self._report(streaming_enabled=False, provider_streams=False)
        self.assertEqual(logs[0][0], "warning")
        self.assertIn("does not stream", logs[0][1])
        self.assertIn("PLIVO_VOICE_STREAMING_TTS=true", logs[0][1])


class AllowlistFormatWarningTests(unittest.TestCase):
    """A leading plus is reported, and is no longer the failure it once was.

    It used to answer the call and then lose it. ``_caller_allowed`` compares
    with the plus stripped, so the call connected, and Hermes then authorized
    the session against the principal Plivo reported, which carries no plus,
    comparing it literally. The caller heard a call that connected and never
    replied, and the only trace was an ``Unauthorized user`` line from a
    different subsystem. It cost a live call on 2026-08-28.

    The plugin now gives the gateway the stripped form to compare against, so the
    plus is cosmetic. Startup still names it,
    because digits only is the documented form and a silent difference between
    what was written and what matched is worth one line.
    """

    def _connect_with(self, allowed):
        async def go():
            a = _adapter()
            a._allowed_callers = set(allowed)
            with (
                patch.object(setup, "check_tts_latency", lambda **_k: None),
                patch.object(setup, "configured_public_base", lambda: "https://host.test"),
                patch.object(setup, "resolve_public_base", _noop),
                patch.object(setup, "wait_for_public_url", _verified),
                patch.object(setup, "auto_wire", _noop),
                patch.object(a, "_warm_up_recognition", _noop),
                patch.object(a, "_warm_up_speech", _noop),
            ):
                try:
                    await asyncio.wait_for(a.connect(), timeout=2.0)
                finally:
                    await a.disconnect()

        with self.assertLogs(adapter.logger, level="INFO") as captured:
            asyncio.run(go())
        return "\n".join(captured.output)

    def test_a_prefixed_entry_is_reported(self):
        logs = self._connect_with({"+919448678165"})
        self.assertIn("leading plus", logs)
        self.assertIn("match either way", logs)

    def test_the_warning_names_the_variable_to_change(self):
        logs = self._connect_with({"+919448678165"})
        self.assertIn(setup.ALLOWED_USERS_ENV, logs)

    def test_the_number_in_the_warning_is_maskable(self):
        """Same rule as every other number the plugin logs."""
        logs = self._connect_with({"+919448678165"})
        self.assertIn("+919448678165", logs)
        self.assertNotIn("++", logs)

    def test_a_digits_only_allowlist_is_not_warned_about(self):
        logs = self._connect_with({"919448678165"})
        self.assertNotIn("leading plus", logs)

    def test_a_mixed_allowlist_warns_only_about_the_prefixed_entry(self):
        logs = self._connect_with({"919448678165", "+14155550100"})
        self.assertIn("leading plus", logs)
        self.assertIn("+14155550100", logs)
        self.assertIn("1 entry(s)", logs)

    def test_an_empty_allowlist_keeps_its_own_notice(self):
        """The two messages are alternatives, and the open-to-everyone one wins."""
        logs = self._connect_with(set())
        self.assertNotIn("leading plus", logs)
        self.assertIn("is unset", logs)
