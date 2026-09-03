"""The teardown command's exit code is what a script or a runbook reads."""
from __future__ import annotations

import pathlib
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from hermes_plivo_voice import unwire

README = pathlib.Path(__file__).resolve().parent.parent / "README.md"


class ExitCodeTests(unittest.TestCase):
    def test_a_successful_undo_exits_zero(self):
        with (
            patch.object(unwire, "load_hermes_env", lambda: ""),
            patch.object(unwire.setup, "unwire", self._returning(True)),
        ):
            self.assertEqual(unwire.main(), 0)

    def test_a_refused_undo_exits_non_zero(self):
        """Exiting zero here would let a runbook uninstall over a live number."""
        with (
            patch.object(unwire, "load_hermes_env", lambda: ""),
            patch.object(unwire.setup, "unwire", self._returning(False)),
        ):
            self.assertEqual(unwire.main(), 1)

    def test_an_unreadable_environment_still_runs_the_undo(self):
        """The note is a warning, not a reason to skip the Plivo call."""
        calls = []

        async def _record():
            calls.append(True)
            return True

        with (
            patch.object(unwire, "load_hermes_env", lambda: "could not load"),
            patch.object(unwire.setup, "unwire", _record),
        ):
            self.assertEqual(unwire.main(), 0)
        self.assertEqual(len(calls), 1)

    @staticmethod
    def _returning(value):
        async def _fn():
            return value

        return _fn


class DocumentedCommandTests(unittest.TestCase):
    def test_the_readme_names_this_module(self):
        """A teardown nobody can find leaves numbers pointing at dead gateways."""
        self.assertIn("python -m hermes_plivo_voice.unwire", README.read_text())


if __name__ == "__main__":
    unittest.main()
