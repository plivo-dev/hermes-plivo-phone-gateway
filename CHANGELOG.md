# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Changed

- **An empty `PLIVO_VOICE_ALLOWED_USERS` refuses inbound callers, out loud.** It
  was documented as admitting everyone, but the gateway refused each turn after
  the call connected, so the caller heard silence. The caller now hears a short
  message, and the doctor fails when neither list is set. `GATEWAY_ALLOWED_USERS`
  and `GATEWAY_ALLOW_ALL_USERS` still admit callers when the list is empty
- The doctor speaks one test word through the configured text-to-speech provider

### Fixed

- A `PLIVO_VOICE_ALLOWED_USERS` entry with a leading `+` now matches. The gateway
  compared it literally with the digits Plivo sends, so the call connected and
  the agent never replied
- Outbound calls to a number that is not also in the inbound list are served. The
  gateway held them to the inbound list, or refused them when it was empty
- The doctor reported text-to-speech as ok when no provider worked, and the
  startup warm-up reported success with no audio. Both now report the failure

## [0.2.1]

### Fixed

- The outbound destination check reached its allowlist through the adapter,
  which imports the gateway, so it raised `ModuleNotFoundError` wherever the
  gateway was absent. `make_call` treats anything without `plivo_block_call` as
  an optional hint, so the check skipped silently and the call was placed. For a
  cost and abuse gate that is the one way it must not fail. It now reads the
  variable directly, and a test asserts the module never imports the adapter

## [0.2.0]

### Changed

- **`PLIVO_VOICE_ALLOWED_USERS` no longer permits outbound calls.** It governs
  who may call the agent. `PLIVO_VOICE_ALLOWED_DESTINATIONS` governs who the
  agent may call, and the two lists are independent, so a number in one is not
  permitted by the other. An installation that placed outbound calls under the
  inbound list has to name those numbers in the new variable before outbound
  works again. One list served both directions before, which meant restricting
  who could call in also restricted who could be called
- An empty inbound list still admits every caller. An empty outbound list
  refuses every call, because an outbound call spends money and rings a
  stranger, where an unexpected inbound call only spends tokens
- This plugin now decides access itself rather than leaving it to the gateway,
  which is what makes the two lists possible. The gateway is handed one variable
  name and compares the principal against it, so it cannot tell a caller dialling
  in from a number the agent dialled. Access is unchanged while both lists are
  empty
- A leading `+` on an allowlist entry is reported at startup rather than warned
  about, and no longer fails `hermes plivo doctor`. Entries match either way now
  that the gateway runs no literal comparison of its own. Digits only remains
  the documented form
- `make_call` in `hermes-plivo-tools` asks this plugin whether a destination is
  permitted before contacting Plivo. A refused number previously reached Plivo,
  rang the person, and was hung up by the answer webhook after the account had
  been billed

### Added

- `hermes plivo doctor` reports a row per direction, because an unset inbound
  list admits everyone while an unset outbound list refuses everyone, and one
  row would have to describe both
- A bare `*` in either list fails the doctor and warns at startup. No wildcard
  exists, so it is matched literally and matches no number, which on the
  outbound list reads as the opposite of what it does
- The listening heartbeat reports peak levels, how many frames passed the speech
  threshold, and the longest consecutive speech streak, instead of the last
  frame's probability. The final frame of a ten-second window is almost always
  silence, so its probability said nothing about whether the caller was heard

### Fixed

- The README claimed `platform_toolsets` was required for a caller to reach any
  tool, and that a plugin platform resolved to an empty toolset list. A plugin's
  toolsets are enabled by default, so the Plivo tools are reachable with or
  without an entry

## [0.1.3]

### Fixed

- The marker that ends a call is no longer spoken to the caller. It moved to a
  form the speech cleaner already strips on every synthesis path, rather than
  one only the whole-file path removed

### Changed

- The barge-in check reads the same normalised audio level the transcriber
  reads, so a caller speaking over the agent is detected at the level the rest
  of the pipeline already agreed on
- The prompt gives the model somewhere to go when an answer will not fit in a
  short reply, instead of only asking for brevity

## [0.1.2]

### Changed

- The distribution is `hermes-plivo-phone-gateway`. The import module stays
  `hermes_plivo_voice`, and `APP_NAME_PREFIX` keeps `hermes-plivo-voice`
  because it names Plivo applications in the customer's account
- The speech-detection dependencies are declared rather than optional, and the
  Python floor rose to 3.11

## [0.1.1]

### Changed

- Depends on `hermes-plivo-tools` instead of asking for a second install, and
  the outbound tool became one seam into that plugin rather than a copy of it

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