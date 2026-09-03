# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.1.0]

First release. A caller dials a Plivo number and holds a live two-way
conversation with a Hermes agent.

### Added

- Voice calls over Plivo Audio Streaming, L16 PCM at 8 kHz in both directions,
  bridged to Hermes' speech recognition, agent turn, and speech synthesis.
  Inbound is answered by this plugin alone. Outbound is placed by the
  `make_call` tool in the `hermes-plivo-tools` plugin, which asks this plugin at call
  time where to answer it, and opens the conversation so the person who answered
  is not met with silence
- Barge-in, so speaking over the agent stops its playback and flushes Plivo's
  buffer
- Streaming synthesis through Hermes' streaming-TTS contract, alongside the
  whole-file path used by the default Edge TTS
- Silero voice activity detection sourced from the faster-whisper install that
  Hermes' default speech recognition already provides. There is deliberately no
  loudness-threshold fallback, because one treats any noise on the line as
  speech and does so quietly, so a missing model fails the start instead
- Keypad (DTMF) input relayed to the agent as text
- Autonomous startup configuration. The plugin hosts its answer webhook and
  media WebSocket, resolves a public URL from configuration or a Cloudflare
  quick tunnel it launches and supervises, and wires the Plivo application and
  phone number over the REST API, idempotently on every start
- `cloudflared` fetched on demand into the Hermes home directory, so no separate
  tunnel install is needed
- Plivo callback signature verification, a short-lived per-call token on the
  media stream URL, and an optional caller allowlist
- Call termination on caller silence, on a maximum length, and on the agent's
  own request through an end-of-call marker that is stripped before the reply is
  spoken

- An agent-placed call is refused rather than made when this gateway holds an
  answer URL that is not serving, because such a call connects to silence and
  still bills. The probe asks the health route, and a hostname that will not
  resolve locally is allowed through, since Plivo resolve it themselves
- An opening turn on an outbound leg, so the person who answers is not met with
  silence, yielding to them if they speak first. The stated purpose is quoted
  inside an instruction rather than sent as the opening itself, because sent raw
  it reads as the callee speaking and a purpose phrased as a question gets
  answered instead of asked
- A re-answered leg resumes rather than reopening. `keepCallAlive` holds a call
  up when the media socket closes and Plivo then re-fetches the answer callback,
  which would otherwise deliver a second greeting over a live conversation
- A startup warning when the caller allowlist holds a number written with a
  leading plus, which this plugin accepts and Hermes then refuses, so the caller
  hears a call that connects and never replies

### Known

- With streaming text-to-speech on, the end-of-call marker is spoken. Hermes
  calls `prepare_tts_text`, which strips it, only on the whole-file path, and the
  streaming hooks carry audio rather than text so the adapter cannot intercept it
- Reply length is requested in the per-turn prompt and not enforced, for the same
  reason. A model that ignores the instruction produces a long spoken answer,
  which the caller can interrupt
- A Plivo number answers through one application, so this plugin and the SMS
  gateway cannot share a number
- Provisioning runs on connect and has no teardown, so uninstalling leaves the
  Plivo application and the number assignment in place