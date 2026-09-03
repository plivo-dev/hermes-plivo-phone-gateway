"""Environment reading and Plivo callback signature verification (V3 and V2)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
from typing import Dict, Optional
from urllib.parse import parse_qsl

logger = logging.getLogger(__name__)

# Plivo signs one callback under several headers, one per scheme. Case-insensitive
# lookup is the framework's job; these are the spellings Plivo documents.
V3_SIGNATURE_HEADERS = ("X-Plivo-Signature-V3", "X-Plivo-Signature-MA-V3")
V2_SIGNATURE_HEADERS = ("X-Plivo-Signature-V2", "X-Plivo-Signature-MA-V2")
V3_NONCE_HEADER = "X-Plivo-Signature-V3-Nonce"
V2_NONCE_HEADER = "X-Plivo-Signature-V2-Nonce"


def env(name: str, default: str = "") -> str:
    """Read an environment variable, treating empty and unset alike.

    Hermes loads ``~/.hermes/.env`` into the process environment, where a
    commented-out or blank assignment arrives as an empty string rather than as
    an absent key, so the default has to cover both.
    """
    return (os.getenv(name) or default).strip()


def loggable_number(number: str) -> str:
    """A phone number in the form Hermes' log redaction recognises.

    ``agent.redact.redact_sensitive_text`` masks a number only when it carries a
    leading plus, so ``+919448678165`` becomes ``+919****8165`` while the bare
    ``919448678165`` passes through untouched. Plivo sends numbers bare on its
    callbacks, so a number logged straight from a callback parameter reaches the
    log in full.

    Restoring the plus before logging lets the existing redactor do its job,
    rather than masking here and having two rules to keep in step.
    """
    digits = (number or "").strip().lstrip("+")
    return f"+{digits}" if digits else ""


def _hmac_base64(data: str, auth_token: str) -> str:
    digest = hmac.new(auth_token.encode(), data.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def _sorted_query_string(query: str) -> str:
    """Sort a query string and rewrite it as ``key=value`` joined by ``&``.

    Sorted by key and then by value, because Plivo groups a repeated key's
    values and sorts within the group, so arrival order does not survive.
    """
    pairs = parse_qsl(query, keep_blank_values=True)
    return "&".join(f"{k}={v}" for k, v in sorted(pairs))


def compute_v3_signature(url: str, params: Dict[str, str], nonce: str, auth_token: str) -> str:
    """Build the V3 signature for a callback.

    The signed string is the URL base, then ``?`` only when a query or POST
    params exist, then the query sorted by key, then ``.`` when both a query and
    params are present, then params sorted by key concatenated as key+value with
    no separators, then ``.`` and the nonce. The conditional ``?`` matters: an
    unconditional one yields ``base?.nonce`` where Plivo signs ``base.nonce``.
    """
    base, _, query = url.partition("?")
    has_query = bool(query)
    has_params = bool(params)

    data = [base]
    if has_query or has_params:
        data.append("?")
    if has_query:
        data.append(_sorted_query_string(query))
    if has_params:
        if has_query:
            data.append(".")
        for key in sorted(params):
            data.append(f"{key}{params[key]}")
    data.append(f".{nonce}")
    return _hmac_base64("".join(data), auth_token)


def compute_v2_signature(url: str, nonce: str, auth_token: str) -> str:
    """Build the older V2-family signature for a callback.

    The signed string is the query-stripped URL followed directly by the nonce.
    No ``?`` and no parameters, so a query-bearing URL still signs over the path
    alone.
    """
    return _hmac_base64(url.partition("?")[0] + nonce, auth_token)


def _matches_any(signature_header: str, expected: str) -> bool:
    """Whether any comma-separated candidate in the header equals ``expected``."""
    for candidate in signature_header.split(","):
        candidate = candidate.strip()
        if candidate and hmac.compare_digest(candidate, expected):
            return True
    return False


def verify_v3(
    url: str,
    params: Dict[str, str],
    signature_header: Optional[str],
    nonce: Optional[str],
    auth_token: str,
) -> bool:
    """Verify a V3-family signature header, accepting any signature it carries."""
    if not signature_header or not nonce or not auth_token:
        return False
    return _matches_any(signature_header, compute_v3_signature(url, params, nonce, auth_token))


def verify_v2(
    url: str,
    signature_header: Optional[str],
    nonce: Optional[str],
    auth_token: str,
) -> bool:
    """Verify a V2-family signature header, accepting any signature it carries."""
    if not signature_header or not nonce or not auth_token:
        return False
    return _matches_any(signature_header, compute_v2_signature(url, nonce, auth_token))


def _candidates(headers, names) -> str:
    """Comma-join the signatures present under ``names`` into one candidate list."""
    return ",".join(v for v in (headers.get(n, "") for n in names) if v)


def verify_request(request, params: Dict[str, str], auth_token: str, public_url: str) -> bool:
    """Verify an aiohttp answer-webhook request against its Plivo signature.

    Plivo sends a signature under several headers at once, each computed under a
    different scheme, and which one carries the value that matches a given
    channel is not something a caller can rely on. Every family present is
    therefore tried and any cryptographic match accepts. That is a strict
    superset of checking one header, so it cannot create a false accept.

    ``public_url`` is the externally visible URL Plivo requested, which is what
    Plivo signed. The locally observed URL cannot be used because the plugin
    sits behind a tunnel or reverse proxy that rewrites host and scheme.
    """
    headers = request.headers
    if verify_v3(
        public_url,
        params,
        _candidates(headers, V3_SIGNATURE_HEADERS),
        headers.get(V3_NONCE_HEADER),
        auth_token,
    ):
        return True
    return verify_v2(
        public_url,
        _candidates(headers, V2_SIGNATURE_HEADERS),
        headers.get(V2_NONCE_HEADER),
        auth_token,
    )


def load_hermes_env() -> str:
    """Read ``HERMES_HOME/.env`` the way the gateway does.

    Hermes loads it at startup, so a plugin never has to. The standalone
    commands run outside the gateway, where nothing has, and every credential
    would read as missing. Returns a note when it could not be loaded, because
    a silent failure blames the reader for a file that was never opened.
    """
    try:
        from hermes_cli.env_loader import load_hermes_dotenv  # type: ignore

        load_hermes_dotenv()
        return ""
    except Exception as exc:
        first = f"{type(exc).__name__}: {exc}"
    try:
        from dotenv import load_dotenv

        home = os.environ.get("HERMES_HOME") or os.path.expanduser("~/.hermes")
        load_dotenv(os.path.join(home, ".env"), override=False)
        return ""
    except Exception as exc:
        return (
            f"could not load the Hermes environment, so anything below may be "
            f"reported missing when it is only unread ({first}, then {exc})"
        )
