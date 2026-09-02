# hermes-plivo-voice

Plivo voice channel for [Hermes Agent](https://github.com/NousResearch/hermes-agent). A caller
dials a [Plivo](https://cx.plivo.com/?utm_source=github&utm_medium=oss&utm_campaign=hermes-plivo-voice-gateway)
number and holds a real-time two-way conversation with the agent.

| Capability | Detail |
|---|---|
| Inbound calls | Any Hermes agent, reachable by phone |
| Outbound calls | The agent places the call and holds the same conversation. Requires [hermes-plivo-tools](#outbound-calls) |
| Interruption | Playback stops within about half a second of the caller speaking |
| Keypad input | DTMF digits reach the agent as text |
| Termination | Idle timeout, maximum length, caller hangup, or the agent finishing |
| Provisioning | Serves its own endpoints, obtains a public URL, and configures Plivo on every start |

Speech-to-text, the model turn and text-to-speech are Hermes settings, shared with every other
channel. This package provides the telephony transport and decides when the caller has stopped
speaking.

## Requirements

| | |
|---|---|
| Hermes Agent | With the gateway. Python 3.10 or later |
| Plivo | An account and a voice-enabled number |
| `ffmpeg` | Only when [streaming text-to-speech](#configuration) is off |

`cloudflared` and the Silero model are fetched automatically when needed.

## Installation

### 1. Install

```bash
pip install hermes-plivo-voice
```

Before the first PyPI release, install from
[the repository](https://github.com/plivo-dev/hermes-plivo-voice-gateway).

### 2. Enable

```bash
hermes plugins enable plivo_voice-platform
hermes plugins list
```

The name includes the `-platform` suffix. Hermes strips it to derive the channel name
`plivo_voice`, and rejects the short form.

### 3. Add credentials

In `~/.hermes/.env`:

```dotenv
PLIVO_AUTH_ID=MAxxxxxxxxxxxxxxxxxx
PLIVO_AUTH_TOKEN=xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
PLIVO_PHONE_NUMBER=+14155550100
```

`hermes gateway setup` lists these three. Everything else is optional and edited in the same
file. A pip-installed plugin does not appear in the `hermes config` screens.

### 4. Start the gateway

```bash
hermes gateway run          # foreground
hermes gateway install      # or as a supervised service
```

The number is callable once the log reads:

```
[plivo_voice] READY. Call +141****0100 to talk to the agent.
```

On a temporary tunnel this takes 30 seconds to 3 minutes while the hostname propagates in DNS.
Setting `PLIVO_VOICE_PUBLIC_URL` removes the delay. Numbers are masked in Hermes logs.

### 5. Verify

```bash
python -m hermes_plivo_voice.doctor
```

Checks credentials, the Plivo API, the registered answer URL, text-to-speech, speech detection
and the caller allowlist. Exits non-zero if a call would fail.

## Outbound calls

This package answers calls. Placing them requires the tools package:

```bash
pip install hermes-plivo-tools
hermes plugins enable plivo-tools
```

That adds `make_call`, `send_sms` and `lookup_number`. `make_call` asks this package where to
answer the call, so an agent-placed call reaches the same conversation an inbound caller does.
No further configuration.

```
Call +14155550100 and ask what time the meeting starts.
```

Installed alone, the tools package answers calls with Plivo's static XML instead.

A call is refused rather than placed when this gateway's answer URL is not responding, or when
Plivo rejects the credentials.

## Configuration

Read from `~/.hermes/.env`. Speech providers are configured in `~/.hermes/config.yaml` under
`stt` and `tts`; see the
[Hermes reference](https://hermes-agent.nousresearch.com/docs/user-guide/features/voice-mode#configuration-reference).

**Required**

| Variable | Purpose |
|---|---|
| `PLIVO_AUTH_ID` | Plivo auth ID |
| `PLIVO_AUTH_TOKEN` | Plivo auth token. Also verifies callback signatures |
| `PLIVO_PHONE_NUMBER` | The answering number, E.164 |

**Optional**

| Variable | Default | Purpose |
|---|---|---|
| `PLIVO_VOICE_PUBLIC_URL` | unset | Public HTTPS base Plivo reaches this package on. Required for deployment; a temporary tunnel is opened when unset |
| `PLIVO_VOICE_STREAMING_TTS` | `false` | `true` speaks the reply as it is generated. Reduces time to first audio from 27 seconds to about 3, and removes the `ffmpeg` requirement. Needs a streaming-capable provider |
| `PLIVO_VOICE_ALLOWED_USERS` | empty | Comma-separated caller numbers, digits only. Empty admits every caller |
| `PLIVO_VOICE_IDLE_TIMEOUT` | `60` | Seconds of caller silence before hangup. `0` disables |
| `PLIVO_VOICE_MAX_CALL_SECONDS` | `600` | Maximum call length. `0` disables |
| `PLIVO_VOICE_MAX_CONCURRENT_CALLS` | `20` | Simultaneous calls. `0` disables. Callers beyond the limit hear a short message |
| `PLIVO_VOICE_AUTO_WIRE` | `true` | `false` leaves the Plivo application and number untouched |
| `PLIVO_VOICE_WS_PORT` | `8791` | Local port for the HTTP and WebSocket server |
| `PLIVO_VOICE_SYSTEM_PROMPT` | built-in | Replaces the per-turn instruction that keeps replies speakable |
| `PLIVO_VOICE_SILERO_MODEL` | auto | Path to a Silero ONNX model, when the bundled copy is unreachable |
| `PLIVO_VOICE_INSECURE_NO_SIGNATURE` | `false` | `true` accepts unverified callbacks. Development only |
| `PLIVO_VOICE_RAW_DUMP` | unset | Path to append raw inbound audio to. Unencrypted |

Audio rates, speech-detection thresholds and interruption sensitivity are not configurable.

## Answer URL

On every start this package creates or updates a Plivo application named
`hermes-plivo-voice-<number>`, points its answer URL at itself, and attaches the number.
Repeated starts are safe. A number answering through an application this package did not create
is left alone.

The answer URL is `<PLIVO_VOICE_PUBLIC_URL>/plivo/voice/answer` and the audio stream is
`<PLIVO_VOICE_PUBLIC_URL>/plivo/voice/ws`. Both are served by this package, so the public URL
must forward WebSocket upgrades as well as HTTP.

Set `PLIVO_VOICE_AUTO_WIRE=false` to configure Plivo manually. The log prints the answer URL to
use. The path and method are fixed; the route accepts POST only.

This is separate from the `make_call` tool's own `answer_url` and `answer_method`, which control
what an agent-placed call is answered by.

## Security

- Answer callbacks are signature-verified against every signature header Plivo sends
- Each call mints a short-lived token carried in the audio WebSocket URL
- Plivo applications and numbers this package did not create are never modified
- `PLIVO_VOICE_ALLOWED_USERS` filters callers. Caller ID is spoofable, so it is a filter rather
  than authentication
- `PLIVO_VOICE_INSECURE_NO_SIGNATURE` and `PLIVO_VOICE_RAW_DUMP` both weaken the above

## Troubleshooting

Run `python -m hermes_plivo_voice.doctor` first.

| Symptom | Cause |
|---|---|
| `Plugin 'plivo_voice' is not installed or bundled` | The enable name needs the `-platform` suffix |
| No Plivo settings in `hermes config` | Expected for a pip-installed plugin. Edit `~/.hermes/.env` |
| `READY` never appears | DNS propagation on a fresh tunnel, up to 3 minutes. A warning instead means the hostname does not resolve locally, which does not affect Plivo |
| Call connects, agent never replies | A caller number in `PLIVO_VOICE_ALLOWED_USERS` written with a leading `+` |
| Agent has no `make_call` | The tools package is not installed or not enabled as `plivo-tools` |
| Outbound call refused before Plivo is contacted | This gateway's answer URL is not responding, or Plivo rejected the credentials |
| Long spoken replies | Reply length is requested in the prompt, not enforced. Interrupt by speaking |

## Uninstalling

Uninstalling does not undo the Plivo side, which leaves calls reaching a gateway that is no
longer running. Undo it first:

```bash
python -c "import asyncio; from hermes_plivo_voice import setup; asyncio.run(setup.unwire())"
pip uninstall hermes-plivo-voice
```

Only an application this package created is touched.

## Development

```bash
python -m unittest discover -s tests
ruff check .
```

`tests/` also holds scripts that drive a synthetic call through a live gateway. See
[tests/README.md](tests/README.md).

## Limitations

- One Plivo number answers through one application, so this package and `hermes-plivo-sms`
  cannot share a number
- Reply length is requested in the per-turn prompt, not enforced
- With streaming text-to-speech on, the end-of-call marker is spoken aloud
- Speech providers are global Hermes settings, so changing one affects every channel

## License

MIT
