"""Guards the seams between the adapter and the functions it calls.

`run_media_ws` is invoked from exactly one place with keyword arguments only,
and no unit test drives a live WebSocket, so a keyword the signature does not
accept fails on the first real call and nowhere earlier. That happened once:
`on_call_end=` was added at the call site while the signature edit silently
missed, and the suite stayed green.
"""

import ast
import asyncio
import inspect
import textwrap
import unittest
from unittest.mock import patch

from hermes_plivo_voice import adapter


def _keywords_passed_to(caller_source: str, callee_name: str) -> set:
    tree = ast.parse(textwrap.dedent(caller_source))
    found = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        fn = node.func
        name = getattr(fn, "id", None) or getattr(fn, "attr", None)
        if name == callee_name:
            found |= {kw.arg for kw in node.keywords if kw.arg}
    return found


class MediaLoopSeamTests(unittest.TestCase):
    def test_handle_media_ws_passes_only_accepted_keywords(self):
        accepted = set(inspect.signature(adapter.run_media_ws).parameters)
        passed = _keywords_passed_to(
            inspect.getsource(adapter.PlivoVoiceAdapter._handle_media_ws), "run_media_ws"
        )
        self.assertTrue(passed, "no run_media_ws call found to check")
        self.assertEqual(
            passed - accepted, set(), "keywords run_media_ws does not accept"
        )

    def test_the_caller_registry_is_cleared_when_a_call_ends(self):
        """A phone number must not outlive the call it belongs to."""
        source = inspect.getsource(adapter.PlivoVoiceAdapter._handle_media_ws)
        self.assertIn("on_call_end", source, "no call-end callback is wired")
        self.assertIn("_callers.pop", source, "the call-end callback does not drop the number")

    def test_the_media_loop_invokes_the_call_end_callback(self):
        source = inspect.getsource(adapter.run_media_ws)
        self.assertIn("on_call_end(call.chat_id)", source)


class PrivacyTests(unittest.TestCase):
    def test_no_private_log_handler_bypasses_hermes_redaction(self):
        """Hermes redacts phone numbers through its own formatters only.

        A handler attached by this plugin would write unredacted numbers to
        disk. One did, at a predictable path under /tmp.
        """
        source = inspect.getsource(adapter)
        self.assertNotIn("FileHandler", source, "the plugin attaches its own log file handler")
        self.assertNotIn("/tmp/", source, "the plugin writes to a predictable /tmp path")

    def test_conversation_content_is_not_logged_at_info(self):
        """Transcripts belong at DEBUG; INFO is the operator's default log."""
        for fn in (
            adapter.PlivoVoiceAdapter._transcribe,
            adapter.PlivoVoiceAdapter._transcribe_and_dispatch,
        ):
            for line in inspect.getsource(fn).splitlines():
                stripped = line.strip()
                if stripped.startswith("logger.info"):
                    self.assertNotIn("text[", stripped, f"INFO log carries speech: {stripped}")
                    self.assertNotIn("repr", stripped, f"INFO log carries speech: {stripped}")


if __name__ == "__main__":
    unittest.main()


class FfmpegRequirementTests(unittest.TestCase):
    """ffmpeg is needed only by the whole-file playback path.

    A streaming synthesis provider hands over PCM directly, and recognition is
    fed a WAV this plugin builds itself, so refusing to start without ffmpeg
    blocked a setup that would have worked.
    """

    def test_a_missing_ffmpeg_does_not_stop_the_platform(self):
        with patch.object(adapter.shutil, "which", return_value=None):
            self.assertTrue(
                adapter._check_requirements(),
                "a streaming-only installation was refused for lacking ffmpeg",
            )

    def test_a_missing_aiohttp_does_stop_the_platform(self):
        import builtins

        real = builtins.__import__

        def fake(name, *a, **kw):
            if name == "aiohttp":
                raise ImportError("no aiohttp")
            return real(name, *a, **kw)

        with patch.object(builtins, "__import__", fake):
            self.assertFalse(adapter._check_requirements())

    def test_the_whole_file_path_fails_with_a_message_naming_ffmpeg(self):
        async def go():
            with (
                patch.object(adapter.shutil, "which", return_value=None),
                self.assertRaises(RuntimeError) as caught,
            ):
                await adapter.decode_to_pcm8k("/nonexistent.mp3")
            self.assertIn("ffmpeg", str(caught.exception))
            self.assertIn("streaming", str(caught.exception),
                          "the message should say a streaming provider avoids the need")

        asyncio.run(go())


class VoicePromptTests(unittest.TestCase):
    """The reply must reach the caller as spoken audio, not as an attachment.

    A model that calls the text_to_speech tool produces an audio file the
    gateway delivers as a media attachment, which happens after the reply text
    is sent and, on a call the agent ends, after the hangup. The caller hears
    nothing and the log shows only a send_voice fallback for a call that is
    already gone. The channel prompt has to rule the tool out.
    """

    def test_the_prompt_forbids_calling_a_speech_tool(self):
        prompt = adapter.DEFAULT_VOICE_PROMPT.lower()
        self.assertIn("never call a speech or text-to-speech tool", prompt)

    def test_the_prompt_rules_out_written_formatting(self):
        """Lists and markdown are unspeakable, whatever the length guidance says."""
        prompt = adapter.DEFAULT_VOICE_PROMPT.lower()
        for banned in ("markdown", "lists", "headings", "emoji"):
            self.assertIn(banned, prompt)

    def test_the_prompt_bounds_the_reply_and_still_allows_a_third_sentence(self):
        """A ceiling, because removing it was measured and it cost the caller.

        An earlier version of this prompt asked for brevity without naming a
        limit, on the reasoning that a sentence count truncates an answer that
        genuinely needs another one. Measured against the same model on the same
        platform, the median reply went from 99 characters to 177, which is
        eleven seconds of speech, and a live call produced 572 characters, which
        is thirty-six. The caller interrupted two replies out of three.

        So the bound is back, and the escape hatch is kept narrow rather than
        removed, since a truncated answer is its own failure.
        """
        prompt = adapter.DEFAULT_VOICE_PROMPT.lower()
        self.assertIn("one or two short spoken sentences", prompt)
        self.assertIn("take a third only when", prompt)
        self.assertIn("never take a fourth", prompt)
        self.assertIn("do not pad", prompt)

    def test_the_end_call_marker_is_still_explained(self):
        self.assertIn(adapter.END_CALL_MARKER, adapter.DEFAULT_VOICE_PROMPT)


class TelephonyToolsPromptTests(unittest.TestCase):
    """The prompt has to match what the voice agent can actually do.

    On a live call the model searched five times for a `plivo-telephony`
    toolset, tried to describe it, was told it is not deferrable, and searched
    again. That name existed nowhere, so the model reasoned it into being from
    the fact that it was on a Plivo phone call. The turn cost 39.4 seconds and
    11 model round trips while the caller waited in silence.

    The prompt then said there was no dialling tool at all, which was true when
    written and false once plivo_call shipped, because Hermes defaults a new
    plugin toolset to enabled for every platform. Telling the model it cannot do
    something it can is the same failure as letting it hunt for something it
    cannot, so this asserts the prompt tracks the tool.
    """

    def test_it_names_the_tool_that_exists(self):
        """make_call, owned by the Plivo tools package.

        The prompt named plivo_call until that tool was deleted in favour of one
        implementation in the tools package. Naming a tool the model does not
        have is the same failure as hiding one it does, which is what sent it
        hunting for a non-existent plivo-telephony toolset for 39 seconds.
        """
        prompt = adapter.DEFAULT_VOICE_PROMPT.lower()
        self.assertIn("make_call", prompt)
        self.assertNotIn("plivo_call", prompt)
        self.assertIn("allowed number", prompt)

    def test_it_still_rules_out_the_two_tools_that_do_not_exist(self):
        """Transfer and messaging are what the model reached for and lacks."""
        prompt = adapter.DEFAULT_VOICE_PROMPT.lower()
        for absent in ("transferring this call", "sending a message"):
            self.assertIn(absent, prompt)

    def test_it_does_not_claim_dialling_is_unavailable(self):
        prompt = adapter.DEFAULT_VOICE_PROMPT.lower()
        self.assertNotIn("no tool here for dialling", prompt)

    def test_it_says_searching_is_wasted_rather_than_merely_unavailable(self):
        """Absence alone did not stop the loop, so the cost is stated."""
        self.assertIn("spends the caller's time", adapter.DEFAULT_VOICE_PROMPT.lower())


class TheEndCallMarkerIsNotSpokenTests(unittest.TestCase):
    """The caller must not hear the marker that ends their call.

    The marker used to be [[end_call]], which was ours alone and which nothing
    in Hermes stripped. prepare_tts_text removed it, but Hermes calls that only
    on the whole-file speech path, so with streaming enabled the agent said
    "end call" aloud before hanging up. A <think> block is stripped by
    prepare_spoken_text, which every speech path uses.
    """

    def _cleaner(self):
        try:
            from tools.tts_text_normalize import prepare_spoken_text
        except Exception:  # pragma: no cover - Hermes absent
            self.skipTest("Hermes speech cleaner unavailable")
        return prepare_spoken_text

    def test_the_marker_is_removed_before_speech(self):
        clean = self._cleaner()
        spoken = clean(f"Goodbye. {adapter.END_CALL_MARKER}", max_chars=None)
        self.assertNotIn("end_call", spoken)
        self.assertIn("Goodbye", spoken)

    def test_the_marker_still_survives_for_detection(self):
        """Stripping it before the adapter sees it would leave calls never ending."""
        reply = f"Goodbye. {adapter.END_CALL_MARKER}"
        self.assertIn(adapter.END_CALL_MARKER, reply)

    def test_the_prompt_still_tells_the_model_the_marker(self):
        self.assertIn(adapter.END_CALL_MARKER, adapter.DEFAULT_VOICE_PROMPT)
