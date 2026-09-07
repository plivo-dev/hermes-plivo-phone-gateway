"""Tests for the pre-flight check."""
import unittest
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
    def _check(self, value):
        from hermes_plivo_voice import adapter
        with patch.object(adapter, "allowed_callers_setting", lambda: value):
            return doctor._allowlist()

    def test_digits_only_passes(self):
        self.assertEqual(self._check("919448678165")[0], doctor.OK)

    def test_a_leading_plus_passes_now_that_the_plugin_owns_the_decision(self):
        """The plugin compares with the plus stripped, and the gateway no longer
        runs a literal comparison of its own, so a plus is cosmetic rather than
        the cause of a call that connects and never replies."""
        self.assertEqual(self._check("+919448678165")[0], doctor.OK)

    def test_an_empty_allowlist_warns_rather_than_fails(self):
        self.assertEqual(self._check("")[0], doctor.WARN)

    def test_a_mixed_allowlist_passes(self):
        self.assertEqual(self._check("919448678165,+14155550100")[0], doctor.OK)

    def test_a_bare_star_fails_because_it_matches_nothing(self):
        state, _, detail = self._check("*")
        self.assertEqual(state, doctor.FAIL)
        self.assertIn("matches no number", detail)


class DestinationCheckTests(unittest.TestCase):
    """Outbound is reported separately because its empty default is the opposite."""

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
