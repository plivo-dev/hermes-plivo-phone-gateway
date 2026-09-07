"""Cross-package contract for the Plivo tools package.

Exposes where an agent-placed call should be answered, and records what the agent
should say once it is. Reads the answer URL from the Plivo application rather than
any local store, refuses when that URL is not serving, and refuses when Plivo
rejects the credentials.

Sync and standard library only, because the caller is. Absent this package the
import fails and the tools package keeps its own static default.
"""
from __future__ import annotations

import base64
import json
import logging
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Optional, Tuple

from . import setup

logger = logging.getLogger(__name__)


class GatewayUnreachable(Exception):
    """Raised rather than letting a call be placed that cannot be answered.

    The answer URL is the whole call. Handing Plivo one that does not serve
    produces a leg that connects, plays nothing and bills, which reads to the
    person who placed it as the agent ignoring them. Refusing states the reason
    instead.

    The attribute is how the tools package tells this apart from the optional
    lookups it deliberately ignores, without importing this module.
    """

    plivo_block_call = True

# Plivo fetches the answer webhook with this. The route is registered POST-only,
# so a GET, which is the tools package's default, gets a 405 and the leg drops.
ANSWER_METHOD = "POST"

_TIMEOUT = 10.0


def _application_answer_url() -> str:
    """The answer URL Plivo already holds for our number, or empty.

    Read from Plivo rather than from anything local. An answer URL decides where a
    call's audio is sent, so a tampered one redirects the conversation instead of
    breaking it, and Plivo's copy is the one an inbound call is already answered
    with, so it cannot be silently wrong.
    """
    auth_id = setup._get_scoped_secret("PLIVO_AUTH_ID", "") or ""
    auth_token = setup._get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
    number = (setup._get_scoped_secret("PLIVO_PHONE_NUMBER", "") or "").strip()
    if not (auth_id and auth_token and number):
        return ""

    app_name = setup.app_name_for(number)
    creds = base64.b64encode(f"{auth_id}:{auth_token}".encode()).decode()
    offset = 0
    while True:
        url = (
            f"{setup.API_BASE}/{auth_id}/Application/"
            f"?limit=20&offset={offset}"
        )
        req = urllib.request.Request(url, headers={"Authorization": f"Basic {creds}"})
        try:
            with urllib.request.urlopen(req, timeout=_TIMEOUT) as resp:
                data = json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                # Credentials are present but Plivo rejected them. Returning
                # empty here would look identical to "no gateway installed", so
                # make_call would quietly place a call answered by static XML and
                # the caller would hear a recording. Say so and block instead.
                raise GatewayUnreachable(
                    "Plivo rejected the credentials in PLIVO_AUTH_ID and "
                    "PLIVO_AUTH_TOKEN, so where to answer this call cannot be "
                    f"read (HTTP {exc.code}). Check both values against the Plivo "
                    "console at https://cx.plivo.com and restart the gateway."
                ) from exc
            logger.warning(
                "[plivo_voice] could not read the answer URL from Plivo (HTTP %s), "
                "so an agent-placed call would not reach this gateway", exc.code,
            )
            return ""
        except (urllib.error.URLError, OSError, ValueError) as exc:
            logger.warning(
                "[plivo_voice] could not reach Plivo to read the answer URL: %s. An "
                "agent-placed call would not reach this gateway.", exc,
            )
            return ""
        objects = data.get("objects") or []
        for app in objects:
            if app.get("app_name") == app_name:
                return str(app.get("answer_url") or "")
        if not (data.get("meta") or {}).get("next") or not objects:
            return ""
        offset += 20


def _probe_answer_url(answer_url: str) -> str:
    """Whether *answer_url* answers from outside, as a ``setup.REACH_*`` verdict.

    The health route is used rather than the answer route, because the answer
    route is a live webhook and a probe is not a call.

    Sync because the tools package is, so this repeats the shape of
    ``setup.probe_public_url`` rather than sharing it. The three verdicts are
    the reason: a hostname that will not resolve here is a fault in this
    machine's resolver and says nothing about whether Plivo can reach it, so it
    must not be treated the same as a tunnel that is refusing connections.
    """
    # Parsed rather than string-matched. A trailing slash or a query string used
    # to make this skip the probe and report verified, so the guard failed open
    # on exactly the hand-edited URLs most likely to be wrong.
    parts = urllib.parse.urlsplit(answer_url)
    path = parts.path.rstrip("/")
    if path != setup.ANSWER_PATH:
        # Wired by hand to something this plugin did not compose, so there is no
        # health route to infer and no basis to refuse.
        return setup.REACH_VERIFIED
    url = urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, setup.HEALTH_PATH, "", "")
    )
    try:
        with urllib.request.urlopen(
            urllib.request.Request(url), timeout=_TIMEOUT
        ) as resp:
            if resp.status == 200:
                return setup.REACH_VERIFIED
            logger.debug("[plivo_voice] %s answered HTTP %s", url, resp.status)
            return setup.REACH_UNREACHABLE
    except urllib.error.HTTPError as exc:
        logger.debug("[plivo_voice] %s answered HTTP %s", url, exc.code)
        return setup.REACH_UNREACHABLE
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, socket.gaierror):
            logger.debug("[plivo_voice] %s does not resolve here: %s", url, exc)
            return setup.REACH_UNRESOLVED
        logger.debug("[plivo_voice] %s not reachable: %s", url, exc)
        return setup.REACH_UNREACHABLE
    except OSError as exc:
        logger.debug("[plivo_voice] %s not reachable: %s", url, exc)
        return setup.REACH_UNREACHABLE


def answer_for_outbound() -> Optional[Tuple[str, str]]:
    """Where and how an agent-placed call should be answered.

    Returns ``(answer_url, answer_method)``, or None when this gateway has no
    answer URL of its own, which leaves the caller to use its own default.

    Raises :class:`GatewayUnreachable` when it has one that is not serving,
    because that is a broken gateway rather than an absent one and quietly
    falling back would place a call the agent cannot hold.
    """
    answer_url = _application_answer_url()
    if not answer_url:
        return None
    verdict = _probe_answer_url(answer_url)
    if verdict == setup.REACH_UNREACHABLE:
        raise GatewayUnreachable(
            "the answer URL currently registered with Plivo is not responding, so a "
            "call placed now would connect to silence. The usual cause is a gateway "
            "that has restarted and not finished configuring Plivo yet, because a new "
            "tunnel hostname has to propagate in DNS first and that takes a couple of "
            "minutes. Wait for the gateway to log READY and try again. If it has "
            "already logged READY, then the tunnel really is down."
        )
    if verdict == setup.REACH_UNRESOLVED:
        logger.info(
            "[plivo_voice] the answer URL does not resolve from this machine; placing "
            "the call anyway, because Plivo resolve it with their own resolvers"
        )
    return answer_url, ANSWER_METHOD


class DestinationRefused(Exception):
    """A destination this gateway would refuse once the call connected.

    Carries ``plivo_block_call`` for the same reason
    :class:`GatewayUnreachable` does, so the tools package can tell a refusal
    it must honour from an optional hint it may ignore.
    """

    plivo_block_call = True


def check_destination(number: str) -> None:
    """Raise when this gateway would refuse to hold a call to *number*.

    The answer webhook refuses a destination the outbound allowlist does not
    name, but only once Plivo has already connected the leg, so the person is
    rung and the account is billed for a call that is then hung up. Asking here
    turns that into a refusal before Plivo is contacted at all.

    Only meaningful when this gateway is the one answering. A caller that has
    its own answer URL is not governed by this allowlist and does not consult
    it.
    """
    # Read through utils rather than the adapter. The adapter imports the
    # gateway, so reaching the list through it made this raise
    # ModuleNotFoundError wherever the gateway is absent, and the caller treats
    # anything without ``plivo_block_call`` as an optional hint. The gate would
    # then have skipped silently, which for a cost and abuse check is the one
    # failure it must not have.
    from . import utils

    raw = utils.env(setup.ALLOWED_DESTINATIONS_ENV)
    allowed = {n.strip() for n in raw.split(",") if n.strip()}
    if not allowed:
        raise DestinationRefused(
            f"{setup.ALLOWED_DESTINATIONS_ENV} is unset, so this gateway refuses every "
            "outbound call. Set it to a comma-separated list of numbers, digits only. "
            f"{setup.ALLOWED_USERS_ENV} governs who may call in and does not grant "
            "outbound."
        )
    if number in allowed or number.lstrip("+") in {n.lstrip("+") for n in allowed}:
        return
    raise DestinationRefused(
        f"{setup.ALLOWED_DESTINATIONS_ENV} does not list that number, so this gateway "
        "would hang up on the call once it connected. Add it to place the call."
    )


def record_call_purpose(request_uuid: str, purpose: str) -> None:
    """Record what the agent should say once *request_uuid* is answered.

    Separate from :func:`answer_for_outbound` because the UUID does not exist
    until the call has been placed, so this is a second call rather than an
    argument that would have to be held somewhere in between.

    Plivo reports the request UUID back as ``CallUUID`` on the answer callback,
    which is how the opening turn finds it again.
    """
    setup.record_call_purpose(request_uuid, purpose)
