"""Guards that every test in this directory is actually collected and run.

``tests/test_audio_utils.py`` and ``tests/test_audio_streaming.py`` were once
written as bare module-level functions, which ``unittest discover`` cannot
collect. The suite ran 25 of 43 tests, printed OK, and exited 0, so eighteen
tests including the Plivo subprotocol regression guard silently never ran. A
test suite that under-reports its own size is worse than one that fails.
"""

import ast
import pathlib
import unittest

TESTS_DIR = pathlib.Path(__file__).resolve().parent
TEST_MODULES = sorted(p for p in TESTS_DIR.glob("test_*.py"))


class SuiteIntegrityTests(unittest.TestCase):
    def test_there_are_test_modules_to_check(self):
        self.assertGreater(len(TEST_MODULES), 1, "test discovery found nothing to verify")

    def test_no_module_holds_uncollectable_bare_test_functions(self):
        """A module-level ``def test_*`` is a pytest idiom that unittest skips."""
        offenders = []
        for path in TEST_MODULES:
            tree = ast.parse(path.read_text())
            for node in tree.body:  # module level only; methods are fine
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                    offenders.append(f"{path.name}::{node.name}")
        self.assertEqual(
            offenders,
            [],
            "these tests will never run under 'unittest discover'; move them "
            "into a unittest.TestCase subclass: " + ", ".join(offenders),
        )

    def test_every_module_contributes_at_least_one_test(self):
        loader = unittest.defaultTestLoader
        empty = []
        for path in TEST_MODULES:
            if path.name == pathlib.Path(__file__).name:
                continue
            suite = loader.loadTestsFromName(f"tests.{path.stem}")
            if suite.countTestCases() == 0:
                empty.append(path.name)
        self.assertEqual(empty, [], f"modules that contribute no tests: {empty}")


if __name__ == "__main__":
    unittest.main()


class DocumentationRotTests(unittest.TestCase):
    """The protocol table in audio_streaming's header is reference material a
    reader will trust, so it must not drift from the code.

    It drifted twice in one session, both times because a text edit silently
    failed to match. Vigilance did not work; this does.
    """

    EVENTS = (
        "start", "media", "dtmf", "stop",
        "playAudio", "checkpoint", "clearAudio",
        "playedStream", "clearedAudio",
    )

    def _header_and_source(self):
        import re

        from hermes_plivo_voice import adapter, audio_streaming

        src = pathlib.Path(audio_streaming.__file__).read_text()
        header = src.split('"""')[1]
        # 'stop' and the acks are compared in the media loop, not built here.
        code = src + pathlib.Path(adapter.__file__).read_text()
        documented = {e for e in self.EVENTS if re.search(rf"\b{e}\b", header)}
        used = {e for e in self.EVENTS if f'"{e}"' in code}
        return documented, used

    def test_every_documented_event_is_really_handled(self):
        documented, used = self._header_and_source()
        self.assertEqual(
            documented - used, set(), "the protocol table documents an event nothing handles"
        )

    def test_every_handled_event_is_documented(self):
        documented, used = self._header_and_source()
        self.assertEqual(
            used - documented, set(), "an event is handled but missing from the protocol table"
        )


class ProviderListRotTests(unittest.TestCase):
    """The README must not enumerate providers that live in Hermes' registry.

    ``setup.streaming_tts_providers`` reads the list from the installed Hermes at
    runtime so a Hermes update is reflected without a change here. A list copied
    into the README defeats that and goes stale silently.
    """

    def test_the_readme_does_not_name_streaming_providers(self):
        """Scanned whole rather than per section, so restructuring cannot slip a
        provider list back in under a heading this test does not know about."""
        readme = pathlib.Path(__file__).resolve().parent.parent / "README.md"
        text = readme.read_text().lower()
        for name in ("elevenlabs", "openai", "gemini", "cartesia", "deepgram", "azure"):
            self.assertNotIn(
                name,
                text,
                f"the README names {name}, which belongs to Hermes' registry",
            )
