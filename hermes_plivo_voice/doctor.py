"""Pre-flight check for the Plivo voice channel.

Runs the things that otherwise only fail on a live call, in the order a call
depends on them, and stops at the first that would break one. Answers "is this
going to work" without spending a call to find out.

Invoked as ``python -m hermes_plivo_voice.doctor``.
"""
from __future__ import annotations

import asyncio
import shutil
import sys
from typing import List, Tuple

from . import setup, utils
from .utils import load_hermes_env

OK = "ok"
WARN = "warn"
FAIL = "fail"

Result = Tuple[str, str, str]  # state, subject, detail


def _credentials() -> Result:
    missing = [n for n in ("PLIVO_AUTH_ID", "PLIVO_AUTH_TOKEN", "PLIVO_PHONE_NUMBER")
               if not (setup._get_scoped_secret(n, "") or "").strip()]
    if missing:
        return FAIL, "credentials", f"not set: {', '.join(missing)}"
    return OK, "credentials", "all three present"


async def _plivo_accepts_them() -> Tuple[Result, str]:
    """Credentials being present says nothing about Plivo accepting them.

    Returns the answer URL alongside the verdict so the next check does not read
    it a second time and risk disagreeing with this one.
    """
    try:
        url = await setup.answer_url_from_plivo()
    except Exception as exc:
        return (FAIL, "Plivo API", f"{type(exc).__name__}: {exc}"), ""
    if not url:
        return (WARN, "Plivo API", (
            "reachable, but no application holds an answer URL for this number yet. "
            "Starting the gateway creates one"
        )), ""
    return (OK, "Plivo API", f"answer URL on file is {url}"), url


async def _answer_url_serves(url: str) -> Result:
    if not url:
        return WARN, "answer URL", "nothing registered yet, so nothing to probe"
    base = url[: -len(setup.ANSWER_PATH)] if url.endswith(setup.ANSWER_PATH) else url
    verdict = await setup.probe_public_url(base)
    if verdict == setup.REACH_VERIFIED:
        return OK, "answer URL", "answers from outside"
    if verdict == setup.REACH_UNRESOLVED:
        return WARN, "answer URL", (
            "does not resolve from this machine, which says nothing about Plivo. "
            "Calls may still work"
        )
    return FAIL, "answer URL", (
        "registered with Plivo but not responding. An incoming call would reach "
        "nothing. Start the gateway and wait for READY"
    )


def _speech() -> List[Result]:
    out: List[Result] = []
    streaming = utils.env("PLIVO_VOICE_STREAMING_TTS").lower() in ("true", "1", "yes")
    if streaming:
        out.append((OK, "text-to-speech", "streaming, so no ffmpeg needed"))
    elif shutil.which("ffmpeg"):
        out.append((OK, "text-to-speech", "whole-file path, ffmpeg present"))
    else:
        out.append((FAIL, "text-to-speech", (
            "whole-file path needs ffmpeg and it is not on PATH. Either install it "
            "or set PLIVO_VOICE_STREAMING_TTS=true"
        )))
    try:
        from . import audio_utils
        audio_utils.make_endpointer(16000)
        out.append((OK, "speech detection", "Silero model found"))
    except Exception as exc:
        out.append((FAIL, "speech detection", str(exc)))
    return out


def _allowlist() -> Result:
    from .adapter import allowed_callers_setting

    entries = [n.strip() for n in allowed_callers_setting().split(",") if n.strip()]
    if not entries:
        return WARN, "inbound allowlist", (
            f"{setup.ALLOWED_USERS_ENV} is unset, so any caller reaches the agent"
        )
    if "*" in entries:
        return FAIL, "inbound allowlist", (
            f"{setup.ALLOWED_USERS_ENV} contains a bare *, which is matched literally and "
            "matches no number. List the numbers instead"
        )
    return OK, "inbound allowlist", f"{len(entries)} caller(s) permitted"


def _destinations() -> Result:
    """Outbound is reported separately because its empty default is the opposite.

    An unset inbound list admits everyone, while an unset outbound list refuses
    everyone, so collapsing the two into one row would have to describe both.
    """
    from .adapter import allowed_destinations_setting

    entries = [n.strip() for n in allowed_destinations_setting().split(",") if n.strip()]
    if not entries:
        return WARN, "outbound allowlist", (
            f"{setup.ALLOWED_DESTINATIONS_ENV} is unset, so the agent cannot place a call. "
            f"{setup.ALLOWED_USERS_ENV} does not grant outbound"
        )
    if "*" in entries:
        return FAIL, "outbound allowlist", (
            f"{setup.ALLOWED_DESTINATIONS_ENV} contains a bare *, which is matched literally "
            "and matches no number. List the numbers instead"
        )
    return OK, "outbound allowlist", f"the agent may call {len(entries)} number(s)"


async def _collect() -> List[Result]:
    results: List[Result] = []
    note = load_hermes_env()
    if note:
        results.append((WARN, "environment", note))
    results.append(_credentials())
    if results[-1][0] == FAIL:
        return results  # everything below needs them
    plivo, answer_url = await _plivo_accepts_them()
    results.append(plivo)
    if plivo[0] == FAIL:
        return results
    results.append(await _answer_url_serves(answer_url))
    results.extend(_speech())
    results.append(_allowlist())
    results.append(_destinations())
    return results


def main() -> int:
    results = asyncio.run(_collect())
    mark = {OK: "ok  ", WARN: "warn", FAIL: "FAIL"}
    for state, subject, detail in results:
        print(f"  [{mark[state]}] {subject}: {detail}")
    failed = sum(1 for state, _, _ in results if state == FAIL)
    warned = sum(1 for state, _, _ in results if state == WARN)
    print()
    if failed:
        print(f"  {failed} check(s) would stop a call from working.")
        return 1
    print(f"  ready{f', {warned} warning(s)' if warned else ''}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
