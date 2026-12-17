# AGENTS.md — hermes-plivo-phone-gateway

Integration context for agents working on this plugin. Read this before
changing anything, and prefer the CLAUDE_NOTES.md in this folder for
session-level history.

## What this is

A Hermes **platform** plugin carrying a real-time two-way voice call over Plivo
**Audio Streaming**. Inbound is answered by this plugin alone. Outbound is
placed by `make_call` in `hermes-plivo-tools`, which asks this plugin at call
time where to answer, so both directions reach the same conversation.

## Four names, and they do not match

| What | Value |
|---|---|
| Distribution (`pip install`) | `hermes-plivo-phone-gateway` |
| Import module | `hermes_plivo_voice` |
| Hermes enable name | `plivo_voice-platform` |
| Platform name | `plivo_voice` |

`APP_NAME_PREFIX` is a fifth kind of name and stays `hermes-plivo-voice`. It
names Plivo applications in the customer's account, so renaming it with the
distribution would orphan every application already created and build
duplicates on the next start. Do not "fix" it.

## Ground truth (do not re-derive from memory)

- Audio is **mu-law 8 kHz** on the Plivo wire. Never 16 kHz. Plivo's frame
  names are the four in `audio_streaming.py`.
- The answer callback carries `Direction`. On an outbound leg the remote party
  is `To`, because `From` is our own number. A missing `Direction` reads as
  inbound and fails closed.
- Voice callbacks are signed `X-Plivo-Signature-V3`. Inbound **messaging** uses
  `X-Plivo-Signature-MA-V3` instead, which is the sms sibling's concern.
- `platform_toolsets` is **not** required for a caller to reach the Plivo
  tools. Plugin toolsets are enabled by default per platform. An entry limits
  what a call can reach; its absence does not empty it. This was documented
  backwards once, so verify by running `_get_platform_tools`, not by reading it.

## Access policy is ours, not the gateway's

Two independent allowlists, no fallback between them.

- `PLIVO_VOICE_ALLOWED_USERS` — who may call the agent. Empty falls back to
  `GATEWAY_ALLOWED_USERS` and `GATEWAY_ALLOW_ALL_USERS`, then refuses. Hermes'
  SECURITY.md 2.6 treats an adapter that fails open without a list as a bug.
- `PLIVO_VOICE_ALLOWED_DESTINATIONS` — who the agent may call. Empty refuses
  every outbound call.

The gateway takes a single `allowed_users_env` and compares the principal
against it, so it cannot tell direction. `PlivoVoiceAdapter` therefore declares
`enforces_own_access_policy` (dynamic, false while both lists are empty) and
`_dm_policy = "allowlist"`, which is the only value the gateway trusts. The
gateway reads the underscored name; `dm_policy` alone is never looked at.

That declaration only counts while no env allowlist is set. With one set, the
gateway compares the caller against it literally, so
`resolved_allowlist_user_ids` supplies both lists with the plus stripped. Do not
drop `allowed_users_env` instead: a `GATEWAY_ALLOWED_USERS` holding another
channel's ids would then refuse every phone caller.

The answer webhook and the gateway must agree. When only the gateway refuses,
the call connects to silence. `tests/test_gateway_authorization.py` runs the
gateway's real check, so extend it with any change here.

**Never define `_is_dm_allowed`.** The gateway would call it with the number
alone, and a direction-blind second opinion refuses a caller this plugin just
admitted, leaving an answered call that never replies.

## Fail-closed invariants

- Refuse a call the gateway cannot answer rather than connecting to silence.
- Outbound with an empty destination list refuses. Money and a stranger's phone
  are on the other side of that decision.
- A missing speech-detection model fails the start. There is deliberately no
  loudness-threshold fallback, because it treats any noise as speech and does
  so quietly.
- Provisioning is idempotent and has a counterpart. `python -m
  hermes_plivo_voice.unwire` must keep working, and it exits non-zero when it
  could not finish.

## Before releasing

Local tests cannot catch a cross-package seam that needs the gateway. 0.2.0
shipped a destination check that raised `ModuleNotFoundError` outside a Hermes
install, which the tools plugin swallowed, so the gate skipped silently and
placed the call. The publish workflow now installs the artifact into a bare
venv and fails if the seam cannot answer on its own. Do not remove that step.

Run `python -m unittest discover -s tests` and `ruff check .` with the Hermes
venv at `~/Desktop/hermes-agent-fresh/.venv/bin/python`, never the system
`python3`, which is 3.9 and below this plugin's floor.

## Publishing

PyPI Trusted Publishing on a `v*` tag, no stored token. `plivo-dev/main` is a
separate lineage from local `main`, so pushing means branching from
`plivo-dev/main`, copying the tree with `git checkout main -- .`, committing,
and pushing that branch to `main`. Return to `main` afterwards or the next
tree copy silently reverts the work. PyPI names and versions are permanent.
