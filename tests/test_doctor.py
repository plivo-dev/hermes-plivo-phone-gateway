"""Tests for the pre-flight check."""
import json
import pathlib
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from hermes_plivo_voice import doctor, setup


def _secrets(**over):
    base = {"PLIVO_AUTH_ID": "aid", "PLIVO_AUTH_TOKEN": "tok",
            "PLIVO_PHONE_NUMBER": "+912269124278"}
    base.update(over)
    return lambda name, default=None: base.get(name, default)


class CredentialCheckTests(unittest.TestCase):
    def test_all_present_passes(self):
        with patch.object(setup, "_get_scoped_secret", _secrets()):
            self.assertEqual(doctor._credentials()[0], doctor.OK)

    def test_a_missing_one_is_named(self):
        with patch.object(setup, "_get_scoped_secret", _secrets(PLIVO_AUTH_TOKEN="")):
            state, _, detail = doctor._credentials()
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("PLIVO_AUTH_TOKEN", detail)

    def test_every_missing_one_is_named(self):
        with patch.object(setup, "_get_scoped_secret", lambda n, d=None: ""):
            _, _, detail = doctor._credentials()
        for name in ("PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_PHONE_NUMBER"):
            self.assertIn(name, detail)


class AllowlistCheckTests(unittest.TestCase):
    def _check(self, value, *, destinations="", allow_all="", shared=""):
        from hermes_plivo_voice import adapter
        with (
            patch.object(adapter, "allowed_callers_setting", lambda: value),
            patch.object(adapter, "allowed_destinations_setting", lambda: destinations),
            patch.dict("os.environ", {
                "GATEWAY_ALLOW_ALL_USERS": allow_all, "GATEWAY_ALLOWED_USERS": shared,
            }),
        ):
            return doctor._allowlist()

    def test_digits_only_passes(self):
        self.assertEqual(self._check("919448678165")[0], doctor.OK)

    def test_a_leading_plus_passes_now_that_the_plugin_owns_the_decision(self):
        """The plugin compares with the plus stripped and hands the gateway the
        stripped form, so a plus is cosmetic rather than the cause of a call that
        connects and never replies. test_gateway_authorization checks that."""
        self.assertEqual(self._check("+919448678165")[0], doctor.OK)

    def test_no_list_at_all_fails_because_every_caller_is_turned_away(self):
        state, _, detail = self._check("")
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("turned away", detail)

    def test_an_outbound_only_install_is_warned_rather_than_failed(self):
        self.assertEqual(self._check("", destinations="919448678165")[0], doctor.WARN)

    def test_a_gateway_open_to_everyone_warns_that_anyone_can_call(self):
        state, _, detail = self._check("", allow_all="true")
        self.assertEqual(state, doctor.WARN)
        self.assertIn("any caller reaches the agent", detail)

    def test_the_shared_gateway_list_warns_rather_than_fails(self):
        state, _, detail = self._check("", shared="14155550100")
        self.assertEqual(state, doctor.WARN)
        self.assertIn("GATEWAY_ALLOWED_USERS", detail)

    def test_a_mixed_allowlist_passes(self):
        self.assertEqual(self._check("919448678165,+14155550100")[0], doctor.OK)

    def test_a_bare_star_fails_because_it_matches_nothing(self):
        state, _, detail = self._check("*")
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("matches no number", detail)


class TextToSpeechCheckTests(unittest.TestCase):
    """A provider that is configured and does not work must not read as ok.

    Hermes reports a missing provider in the tool's return value rather than by
    raising, so the check has to look at the audio. No test here reaches a real
    provider.
    """

    def _check(self, *, tool=None, streamer=None, streaming="", ffmpeg="/usr/bin/ffmpeg"):
        import tools.tts_streaming as ts
        import tools.tts_tool as tt

        def _unexpected(**_kw):
            raise AssertionError("the whole-file path was not expected to run")

        with (
            patch.object(tt, "text_to_speech_tool", tool or _unexpected),
            patch.object(ts, "resolve_streaming_provider", lambda _cfg: streamer),
            patch.object(doctor.shutil, "which", lambda _name: ffmpeg),
            patch.dict("os.environ", {"PLIVO_VOICE_STREAMING_TTS": streaming}),
        ):
            return doctor._text_to_speech()

    @staticmethod
    def _speaks(text=None, output_path=None, **_kw):
        pathlib.Path(output_path).with_suffix(".ogg").write_bytes(b"\x00" * 64)
        return json.dumps({"success": True})

    @staticmethod
    def _no_provider(**_kw):
        return json.dumps({"success": False, "error": "No TTS provider available."})

    def test_audio_coming_back_passes(self):
        state, _, detail = self._check(tool=self._speaks)
        self.assertEqual(state, doctor.OK)
        self.assertIn("64 bytes", detail)

    def test_a_missing_provider_fails_and_says_why(self):
        state, _, detail = self._check(tool=self._no_provider)
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("No TTS provider available", detail)

    def test_a_provider_that_raises_fails(self):
        def _boom(**_kw):
            raise RuntimeError("provider\ndown")

        state, _, detail = self._check(tool=_boom)
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("provider down", detail)

    def test_a_working_streamer_passes(self):
        streamer = SimpleNamespace(stream=lambda _text: iter([b"\x00" * 32]))
        self.assertEqual(self._check(streamer=streamer, streaming="true")[0], doctor.OK)

    def test_a_streamer_that_yields_nothing_fails(self):
        streamer = SimpleNamespace(stream=lambda _text: iter([]))
        self.assertEqual(self._check(streamer=streamer, streaming="true")[0], doctor.FAIL)

    def test_streaming_without_a_streamer_is_checked_on_the_path_it_falls_back_to(self):
        self.assertEqual(
            self._check(tool=self._no_provider, streaming="true")[0], doctor.FAIL)
        self.assertEqual(self._check(tool=self._speaks, streaming="true")[0], doctor.OK)
        self.assertEqual(
            self._check(tool=self._speaks, streaming="true", ffmpeg=None)[0], doctor.FAIL)

    def test_missing_ffmpeg_fails_without_calling_the_provider(self):
        state, _, detail = self._check(ffmpeg=None)
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("ffmpeg", detail)


class DestinationCheckTests(unittest.TestCase):
    """Outbound is reported separately because the two lists are independent."""

    def _check(self, value):
        from hermes_plivo_voice import adapter
        with patch.object(adapter, "allowed_destinations_setting", lambda: value):
            return doctor._destinations()

    def test_an_empty_outbound_list_warns_that_no_call_can_be_placed(self):
        state, _, detail = self._check("")
        self.assertEqual(state, doctor.WARN)
        self.assertIn("cannot place a call", detail)

    def test_listed_destinations_pass(self):
        self.assertEqual(self._check("919448678165")[0], doctor.OK)

    def test_a_bare_star_fails(self):
        self.assertEqual(self._check("*")[0], doctor.FAIL)


class OrderingTests(unittest.TestCase):
    """Later checks need credentials, so a failure there stops the run."""

    def test_missing_credentials_short_circuits(self):
        import asyncio

        called = []

        async def _never():
            called.append(True)
            return ""

        with (
            patch.object(setup, "_get_scoped_secret", lambda n, d=None: ""),
            patch.object(setup, "answer_url_from_plivo", _never),
            patch.object(doctor, "load_hermes_env", lambda: None),
        ):
            results = asyncio.run(doctor._collect())
        self.assertEqual(len(results), 1)
        self.assertEqual(called, [], "reached Plivo without credentials")


class ExitCodeTests(unittest.TestCase):
    def test_a_failure_exits_non_zero(self):
        with patch.object(doctor, "_collect", _fake_collect([(doctor.FAIL, "x", "y")])):
            self.assertEqual(doctor.main(), 1)

    def test_warnings_alone_exit_zero(self):
        with patch.object(doctor, "_collect", _fake_collect([(doctor.WARN, "x", "y")])):
            self.assertEqual(doctor.main(), 0)

    def test_all_clear_exits_zero(self):
        with patch.object(doctor, "_collect", _fake_collect([(doctor.OK, "x", "y")])):
            self.assertEqual(doctor.main(), 0)


def _fake_collect(results):
    async def _c():
        return results
    return _c


if __name__ == "__main__":
    unittest.main()


class SingleReadTests(unittest.TestCase):
    """The answer URL is read once and passed on.

    Two reads can disagree, and the second would report on a value the first
    never saw.
    """

    def test_plivo_is_read_once(self):
        import asyncio

        reads = []

        async def _read():
            reads.append(True)
            return "https://h.test" + setup.ANSWER_PATH

        async def _probe(_base, **kw):
            return setup.REACH_VERIFIED

        with (
            patch.object(doctor, "load_hermes_env", lambda: ""),
            patch.object(setup, "_get_scoped_secret", _secrets()),
            patch.object(setup, "answer_url_from_plivo", _read),
            patch.object(setup, "probe_public_url", _probe),
            patch.object(doctor, "_speech", lambda: []),
            patch.object(doctor, "_allowlist", lambda: (doctor.OK, "a", "b")),
        ):
            asyncio.run(doctor._collect())
        self.assertEqual(len(reads), 1, "the Plivo API was read more than once")


class EnvironmentNoteTests(unittest.TestCase):
    """A diagnostic that cannot read the environment must not blame the user."""

    def test_a_load_failure_is_reported(self):
        import asyncio

        with (
            patch.object(doctor, "load_hermes_env", lambda: "could not load"),
            patch.object(setup, "_get_scoped_secret", lambda n, d=None: ""),
        ):
            results = asyncio.run(doctor._collect())
        self.assertEqual(results[0][1], "environment")
        self.assertEqual(results[0][0], doctor.WARN)

    def test_a_clean_load_adds_no_row(self):
        import asyncio

        with (
            patch.object(doctor, "load_hermes_env", lambda: ""),
            patch.object(setup, "_get_scoped_secret", lambda n, d=None: ""),
        ):
            results = asyncio.run(doctor._collect())
        self.assertEqual(results[0][1], "credentials")
