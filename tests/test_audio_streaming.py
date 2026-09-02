"""Tests for the Plivo Audio Streaming protocol layer (pure parse/build)."""

import base64
import inspect
import json
import unittest

from hermes_plivo_voice import audio_streaming


class AnswerDocumentTests(unittest.TestCase):
    def test_answer_xml_is_bidirectional_l16_8k(self):
        xml = audio_streaming.answer_xml("wss://example.com/plivo/voice/ws")
        self.assertIn('bidirectional="true"', xml)
        self.assertIn('contentType="audio/x-l16;rate=8000"', xml)
        self.assertIn("wss://example.com/plivo/voice/ws</Stream>", xml)
        self.assertTrue(xml.startswith("<Response><Stream"))
        self.assertTrue(xml.endswith("</Response>"))


class FrameParsingTests(unittest.TestCase):
    def test_parse_start_frame(self):
        raw = json.dumps(
            {
                "event": "start",
                "sequenceNumber": 1,
                "start": {
                    "callId": "abc",
                    "streamId": "str-1",
                    "accountId": "MA1",
                    "tracks": ["inbound"],
                },
            }
        )
        f = audio_streaming.parse_frame(raw)
        self.assertEqual(f.event, "start")
        self.assertEqual(f.stream_id, "str-1")
        self.assertEqual(f.call_id, "abc")

    def test_parse_media_frame_decodes_pcm(self):
        pcm = b"\x01\x02\x03\x04" * 40  # 160 bytes of fake L16
        raw = json.dumps(
            {
                "event": "media",
                "sequenceNumber": 42,
                "streamId": "str-1",
                "media": {
                    "track": "inbound",
                    "chunk": 41,
                    "payload": base64.b64encode(pcm).decode(),
                },
            }
        )
        f = audio_streaming.parse_frame(raw)
        self.assertEqual(f.event, "media")
        self.assertEqual(f.stream_id, "str-1")
        self.assertEqual(f.pcm, pcm)

    def test_parse_dtmf_and_stop(self):
        d = audio_streaming.parse_frame(json.dumps({"event": "dtmf", "dtmf": {"digit": "5"}}))
        self.assertEqual(d.event, "dtmf")
        self.assertEqual(d.dtmf, "5")
        s = audio_streaming.parse_frame(json.dumps({"event": "stop", "streamId": "str-1"}))
        self.assertEqual(s.event, "stop")


class OutboundFrameTests(unittest.TestCase):
    def test_play_audio_roundtrips_payload(self):
        pcm = b"\x10\x00" * 80
        frame = json.loads(audio_streaming.play_audio(pcm))
        self.assertEqual(frame["event"], "playAudio")
        self.assertEqual(frame["media"]["contentType"], "audio/x-l16")
        self.assertEqual(frame["media"]["sampleRate"], 8000)
        self.assertEqual(base64.b64decode(frame["media"]["payload"]), pcm)

    def test_clear_audio_names_the_stream(self):
        c = json.loads(audio_streaming.clear_audio("str-1"))
        self.assertEqual(c, {"event": "clearAudio", "streamId": "str-1"})


class SubprotocolTests(unittest.TestCase):
    def test_plivo_subprotocol_constant_is_exact(self):
        """Plivo negotiates this exact subprotocol; the handshake fails otherwise.

        Guards against a rename or refactor silently rewriting the literal, which
        happened once and was only caught by reading a gateway warning. aiohttp
        logs a mismatch and proceeds, so nothing else surfaces the breakage.
        """
        from hermes_plivo_voice import adapter

        source = inspect.getsource(adapter.run_media_ws)
        self.assertIn(
            '"audio.drachtio.org"', source, "the Plivo subprotocol literal was altered"
        )
        self.assertNotIn("audio_utils.drachtio", source)


if __name__ == "__main__":
    unittest.main()
