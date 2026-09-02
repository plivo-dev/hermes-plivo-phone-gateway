# Tests

## Unit tests (pure layers, no Hermes runtime)

    python -m unittest discover -s tests

Covers resampling, level normalization, the VAD endpointer (all in `audio_utils`), the
Plivo Audio Streaming frame codec, signature verification, and the provisioning helpers.

`test_suite_integrity.py` asserts that every module here actually contributes tests to
that command. Two files were once written as bare pytest-style functions, which
`unittest discover` cannot collect, so the suite silently ran 25 of 43 tests and still
exited 0. `test_packaging.py` asserts that the environment variables the code reads, the
`plugin.yaml` prompts, and the README table all name the same set.

## End-to-end (real Hermes runtime)

These exercise the adapter inside a live Hermes gateway. They require the plugin
installed into a Hermes venv (`pip install -e .`) and a configured STT+TTS.

`run_gateway_inprocess.py` starts the gateway by driving `gateway.run.start_gateway`
directly, in a single foreground process, which keeps a debugger and a traceback in
the same terminal as the run. It exists for that, not because the CLI is broken.

An earlier note here claimed `hermes gateway run` self-re-execs and double-binds the
media port. That was wrong, and it was a misreading of a port conflict. Verified on
2026-09-01: `hermes gateway run` works, and it refuses to start only when a gateway
is already supervised by launchd, saying so and recommending `hermes gateway restart`.
An operator should use `hermes gateway run`, `hermes gateway start` or
`hermes gateway restart`, never this script.

    python tests/run_gateway_inprocess.py      # leave running in one terminal

`synthetic_call_e2e.py` acts as a synthetic Plivo caller and follows the same steps Plivo
does. It posts a signed answer callback (computing the V3 signature with the auth token from
`~/.hermes/.env`), reads the Stream URL and its short-lived stream token out of the returned
XML, connects to the media WebSocket with the `audio.drachtio.org` subprotocol, streams a
synthesized question in as `media` frames, then collects the agent's `playAudio` reply and
writes it to `/tmp/plivo_reply.wav`. Because it goes through the answer webhook, it also
exercises signature verification and the stream-token gate.

Run the gateway with `PLIVO_VOICE_PUBLIC_URL=https://ws-audit.example.invalid` and
`PLIVO_VOICE_AUTO_WIRE=false` for these tests, which keeps them off the network and leaves
the Plivo account untouched.

    python tests/synthetic_call_e2e.py

A passing run prints `E2E: SUCCESS` and the reply audio transcribes back to the
agent's spoken answer (verified: asking "what is two plus two" returns audio that
transcribes to "2 plus 2 equals 4").
