"""Autonomous configuration: public-URL provisioning + Plivo answer-URL wiring.

Runs inside the plugin's ``connect()`` so the operator configures only
credentials and a phone number; the plugin does the rest at every start.

Public URL — hybrid resolution order:
  1. ``PLIVO_VOICE_PUBLIC_URL`` (an https base, e.g. a server host or a named
     Cloudflare tunnel) — the stable production path.
  2. Otherwise spawn a Cloudflare quick tunnel (``cloudflared tunnel --url``)
     and read the assigned ``trycloudflare.com`` URL back. Zero-setup dev/demo
     path; the URL rotates per run and is testing-grade.

Plivo wiring — idempotent check-before-set at every start (mirrors the
bluebubbles ``_register_webhook`` precedent): find-or-create the Plivo
application, point its answer_url at this plugin, attach the phone number.
Re-pointing is automatic when the public URL changed. Disable with
``PLIVO_VOICE_AUTO_WIRE=false``.

Secrets are read with the profile-scoped pattern used by the bundled plugins
(sms/slack/whatsapp): scoped store first, ``os.environ`` fallback on the
default profile.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import platform
import re
import shutil
import stat
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlparse

from .utils import env
from .utils import loggable_number as _loggable

logger = logging.getLogger(__name__)

APP_NAME_PREFIX = "hermes-plivo-voice"
API_BASE = "https://api.plivo.com/v1/Account"
ANSWER_PATH = "/plivo/voice/answer"
# Every bundled platform names its allowlist <PLATFORM>_ALLOWED_USERS, and
# Hermes reads the declared name itself, so this one follows the convention.
# It governs inbound only. A caller reaching the agent and the agent reaching
# someone are different permissions, and one list for both meant restricting
# who may call in also restricted who could be called.
ALLOWED_USERS_ENV = "PLIVO_VOICE_ALLOWED_USERS"
# Outbound destinations, independent of the inbound list. Empty refuses every
# outbound call rather than allowing every one, because an outbound call spends
# money and rings a stranger, where an unexpected inbound call only spends
# tokens.
ALLOWED_DESTINATIONS_ENV = "PLIVO_VOICE_ALLOWED_DESTINATIONS"


def gateway_admits(caller: str) -> bool:
    """Whether Hermes' own settings admit a caller this plugin does not list.

    With no list of its own to consult, the gateway falls back to these two and
    then refuses. Compared literally, because the gateway does, and a yes here
    that the gateway turns into a no is a call that connects to silence.
    """
    if env("GATEWAY_ALLOW_ALL_USERS").lower() in ("true", "1", "yes"):
        return True
    shared = {n.strip() for n in env("GATEWAY_ALLOWED_USERS").split(",") if n.strip()}
    return "*" in shared or bool(caller and caller in shared)


def describe_unlisted_callers() -> str:
    """What happens to an inbound caller while ``ALLOWED_USERS_ENV`` is unset."""
    if gateway_admits(""):
        return (
            "any caller reaches the agent, because Hermes is set to allow every user. "
            f"Set {ALLOWED_USERS_ENV} to limit who can call"
        )
    if env("GATEWAY_ALLOWED_USERS"):
        return (
            "only numbers in GATEWAY_ALLOWED_USERS can call the agent, written the way "
            "Plivo sends them, digits only. Every other caller is turned away"
        )
    return (
        "every incoming call is turned away. Set it to a comma-separated list of the "
        "numbers that may call the agent"
    )


WS_PATH = "/plivo/voice/ws"
# Unauthenticated by design and reachable through the public URL, so it returns
# a fixed string and nothing about the account, the number, or live calls.
HEALTH_PATH = "/plivo/voice/health"
_TUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

_CLOUDFLARED_RELEASE = "https://github.com/cloudflare/cloudflared/releases/latest/download"
_CLOUDFLARED_ASSETS = {
    ("Darwin", "arm64"): "cloudflared-darwin-arm64.tgz",
    ("Darwin", "x86_64"): "cloudflared-darwin-amd64.tgz",
    ("Linux", "x86_64"): "cloudflared-linux-amd64",
    ("Linux", "aarch64"): "cloudflared-linux-arm64",
    ("Linux", "arm64"): "cloudflared-linux-arm64",
    ("Windows", "AMD64"): "cloudflared-windows-amd64.exe",
}


def _hermes_bin_dir() -> Path:
    home = Path(os.getenv("HERMES_HOME") or (Path.home() / ".hermes"))
    return home / "bin"


def _download_cloudflared() -> Optional[str]:
    """Fetch Cloudflare's official cloudflared binary into the Hermes bin dir.

    The tunnel is a Go binary with no package on PyPI, so it cannot be declared as
    a Python dependency, and fetching the official release on first use avoids
    both a separate install step and an unofficial PyPI wrapper.

    Cloudflare publishes no checksum or signature alongside the release, so the
    only integrity guarantee is HTTPS transport. Set PLIVO_VOICE_PUBLIC_URL to
    skip this path entirely.
    """
    asset = _CLOUDFLARED_ASSETS.get((platform.system(), platform.machine()))
    if not asset:
        logger.error(
            "[plivo_voice] no official cloudflared build for %s/%s; install it manually "
            "or set PLIVO_VOICE_PUBLIC_URL",
            platform.system(), platform.machine(),
        )
        return None
    target_dir = _hermes_bin_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / ("cloudflared.exe" if asset.endswith(".exe") else "cloudflared")
    url = f"{_CLOUDFLARED_RELEASE}/{asset}"
    logger.info("[plivo_voice] downloading cloudflared from %s", url)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            staged = Path(tmp) / asset
            with urllib.request.urlopen(url, timeout=120) as resp, open(staged, "wb") as fh:
                shutil.copyfileobj(resp, fh)
            if asset.endswith(".tgz"):
                with tarfile.open(staged) as tar:
                    member = next(
                        (m for m in tar.getmembers()
                         if m.isfile() and Path(m.name).name == "cloudflared"),
                        None,
                    )
                    if member is None:
                        raise RuntimeError("archive contained no cloudflared binary")
                    # filter="data" refuses members that would write outside the
                    # destination. Without it an archive can escape via an
                    # absolute path or "..": CVE-2007-4559, PEP 706. The default
                    # only becomes safe in Python 3.14.
                    tar.extract(member, tmp, filter="data")
                shutil.move(str(Path(tmp) / member.name), str(target))
            else:
                shutil.move(str(staged), str(target))
        # Set the mode outright. The archive member carries its own permissions
        # through extraction, so OR-ing in owner-execute would leave group and
        # world execute in place.
        target.chmod(stat.S_IRWXU)
        logger.info("[plivo_voice] cloudflared installed at %s", target)
        return str(target)
    except Exception as exc:
        logger.error("[plivo_voice] could not download cloudflared (%s)", exc)
        return None


async def ensure_cloudflared() -> Optional[str]:
    """Return a usable cloudflared path, fetching it once if necessary."""
    found = shutil.which("cloudflared")
    if found:
        return found
    local = _hermes_bin_dir() / ("cloudflared.exe" if os.name == "nt" else "cloudflared")
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)
    return await asyncio.to_thread(_download_cloudflared)


def streaming_tts_providers() -> list:
    """The streaming-capable TTS providers Hermes currently registers.

    Read from Hermes at runtime rather than hardcoded, so a provider added or
    removed by a Hermes update is reflected without a change here.
    """
    try:
        from tools.tts_streaming import _REGISTRY

        return sorted(_REGISTRY)
    except Exception:
        try:
            from tools.tts_streaming import _PROVIDER_PRIORITY

            return list(_PROVIDER_PRIORITY)
        except Exception:
            return []


def check_reachable_tools(platform: str) -> None:
    """Say which tools a caller can reach, and warn about ones that cannot work.

    A tool the agent can call but which cannot succeed still costs the caller the
    time it takes to fail and be retried. One unavailable web tool turned a
    single measured turn into sixteen seconds of silence, where the same failure
    in a chat window is an invisible blip. That asymmetry is why this is worth a
    startup line.

    ``platform_toolsets`` is keyed by the platform's own name and looked up
    exactly, so an entry under a neighbouring name does not apply. No entry means
    no restriction rather than no tools, which is easy to read the wrong way
    round.
    """
    try:
        from hermes_cli.config import read_raw_config

        entries = (read_raw_config() or {}).get("platform_toolsets") or {}
        named = entries.get(platform)
        restricted = isinstance(named, list)
        if restricted:
            logger.info(
                "[plivo_voice] a caller can reach these toolsets: %s",
                ", ".join(str(t) for t in named) or "none",
            )
        else:
            logger.info(
                "[plivo_voice] platform_toolsets has no %s entry, so a caller can "
                "reach every toolset except the disabled ones. Add one under that "
                "exact key to limit what a phone call can do.", platform,
            )

        web_reachable = not restricted or "web" in [str(t) for t in named]
        unusable = _unusable_web_backends() if web_reachable else []
        if unusable:
            logger.warning(
                "[plivo_voice] a caller can reach the web tools, but the backend "
                "each would use is unavailable (%s), so a turn that reaches for "
                "one pays the time it takes to fail and be retried. Configure a "
                "backend with 'hermes tools', or keep 'web' out of the %s "
                "toolsets.", ", ".join(unusable), platform,
            )
    except Exception as exc:  # pragma: no cover - Hermes internals vary
        logger.debug("[plivo_voice] could not report reachable tools: %s", exc)


def _unusable_web_backends() -> list:
    """Names of the web backends a call would dispatch to and which cannot work.

    Deliberately not ``check_web_api_key()``, which is the gate that decides
    whether to offer the tools at all. That gate walks the provider registry and
    answers True whenever any provider is available, while the dispatcher then
    resolves a specific backend and uses it even when that one is unavailable.
    Measured here, the gate said True and the resolved backend was firecrawl with
    no credentials, which is how the tools were offered to the model and failed
    on every call.

    So the honest question is whether the backend that will actually be used is
    available, asked once per capability.
    """
    from tools.web_tools import (
        _get_extract_backend,
        _get_search_backend,
        _is_backend_available,
    )

    unusable = []
    for capability, resolve in (("search", _get_search_backend),
                                ("extract", _get_extract_backend)):
        backend = resolve()
        if backend and not _is_backend_available(backend):
            unusable.append(f"{capability} via {backend}")
    return unusable


WHOLE_FILE = "whole-file"


def synthesize_sample(*, streaming: bool) -> Tuple[str, int]:
    """Speak one word through the path a reply takes, and discard the audio.

    Returns what spoke it and how many bytes came back. Raises when no audio did,
    because Hermes reports a missing or failing provider in its return value
    rather than by raising, and a reply that fails that way is dropped in silence.
    """
    if streaming:
        from tools.tts_streaming import resolve_streaming_provider
        from tools.tts_tool import _load_tts_config

        streamer = resolve_streaming_provider(_load_tts_config())
        if streamer is not None:
            size = sum(len(chunk) for chunk in streamer.stream("ok"))
            if not size:
                raise RuntimeError(f"{type(streamer).__name__} returned no audio")
            return type(streamer).__name__, size
        # A provider that cannot stream is spoken through the whole-file path.

    from tools.tts_tool import text_to_speech_tool

    with tempfile.TemporaryDirectory() as tmp:
        result = text_to_speech_tool(text="ok", output_path=os.path.join(tmp, "sample.mp3"))
        # Summed over the directory, since a provider may pick its own extension.
        size = sum(f.stat().st_size for f in Path(tmp).rglob("*") if f.is_file())
    if not size:
        try:
            reason = json.loads(result).get("error")
        except (TypeError, ValueError, AttributeError):
            reason = None
        raise RuntimeError(reason or "the provider returned no audio")
    return WHOLE_FILE, size


def check_tts_latency(*, streaming_enabled: bool) -> None:
    """Report how a reply will actually reach the caller.

    Two separate things have to be true before a reply is spoken as it is
    generated. The configured Hermes provider has to support streaming, and the
    plugin's own streaming path has to be turned on with
    ``PLIVO_VOICE_STREAMING_TTS``. Either one alone means the caller still waits
    for the whole reply to be synthesized and decoded, which is the largest
    controllable source of latency on a call.

    This once reported only the provider's capability, and said "streaming text
    to speech active (provider openai)" on a process that then warmed and used
    the whole-file path, because the plugin flag was unset. An operator reading
    that had no way to tell what was actually happening.
    """
    try:
        from tools.tts_streaming import resolve_streaming_provider
        from tools.tts_tool import _get_provider, _load_tts_config

        cfg = _load_tts_config()
        provider = _get_provider(cfg)
        provider_streams = resolve_streaming_provider(cfg) is not None
        options = streaming_tts_providers()
        named = ", ".join(options) if options else "see the Hermes text-to-speech docs"

        if streaming_enabled and provider_streams:
            logger.info(
                "[plivo_voice] streaming text to speech active (provider %s), so a reply is "
                "spoken as it is generated.", provider,
            )
        elif streaming_enabled and not provider_streams:
            logger.warning(
                "[plivo_voice] PLIVO_VOICE_STREAMING_TTS is on, but the configured provider "
                "(%s) cannot stream, so every reply is still synthesized as a whole file "
                "before the caller hears anything. Set tts.provider in ~/.hermes/config.yaml "
                "to a streaming provider (%s) and supply its API key.",
                provider, named,
            )
        elif provider_streams:
            logger.info(
                "[plivo_voice] the configured provider (%s) can stream, but "
                "PLIVO_VOICE_STREAMING_TTS is unset, so a reply is synthesized as a whole "
                "file and the caller waits for all of it. Set PLIVO_VOICE_STREAMING_TTS=true "
                "to speak a reply as it is generated.", provider,
            )
        else:
            logger.warning(
                "[plivo_voice] the configured text-to-speech provider (%s) does not stream, "
                "so the caller hears nothing until the whole reply is synthesized and "
                "decoded. For lower latency set tts.provider in ~/.hermes/config.yaml to a "
                "streaming provider (%s), supply its API key, and set "
                "PLIVO_VOICE_STREAMING_TTS=true.",
                provider, named,
            )
    except Exception as exc:  # pragma: no cover - config shapes vary
        logger.debug("[plivo_voice] could not check the text-to-speech provider: %s", exc)

try:  # Hermes runtime: profile-scoped secret store (same pattern as sms/adapter.py)
    from agent.secret_scope import UnscopedSecretError as _UnscopedSecretError
    from agent.secret_scope import get_secret as _scoped_get_secret
except Exception:  # pragma: no cover - importable outside a Hermes runtime
    _UnscopedSecretError = KeyError  # type: ignore[assignment,misc]

    def _scoped_get_secret(name, default=None):  # type: ignore[no-redef]
        return os.getenv(name, default)


def _get_scoped_secret(name: str, default: Optional[str] = None) -> Optional[str]:
    """Scope-aware credential read with the default-profile env fallback."""
    try:
        val = _scoped_get_secret(name, default)
    except _UnscopedSecretError:
        val = os.getenv(name)
    return val if val is not None else default


def app_name_for(number: str) -> str:
    """Plivo application name keyed by the digits-only phone number.

    Each number maps to exactly one deterministic application, so re-wiring a
    given number updates its own app and never collides with the app for a
    different number.
    """
    return f"{APP_NAME_PREFIX}-{re.sub(r'[^0-9]', '', number)}"


async def _app_is_ours(http, acct: str, app_id: str) -> bool:
    """Whether a Plivo application was created by this plugin.

    Ownership is read from the name rather than tracked in state, because the
    plugin keeps no local record between runs. Every application it creates is
    named ``hermes-plivo-voice-<digits>`` (see :func:`app_name_for`), so a name
    outside that prefix belongs to something else on the account.
    """
    try:
        async with http.get(f"{acct}/Application/{app_id}/") as r:
            if r.status != 200:
                return False
            app = await r.json()
    except Exception:
        return False
    return str(app.get("app_name") or "").startswith(f"{APP_NAME_PREFIX}-")


def _normalize_base(url: str) -> str:
    """Reduce a configured public URL to an https base with no trailing slash.

    A WebSocket URL reduces to its host, a bare host gains a scheme, and
    ``http://`` is upgraded, because Plivo fetches the answer URL over TLS and
    the media stream URL is derived from this one.
    """
    url = url.strip().rstrip("/")
    if url.startswith(("wss://", "ws://")):
        url = "https://" + urlparse(url).netloc
    elif url.startswith("http://"):
        logger.warning(
            "[plivo_voice] PLIVO_VOICE_PUBLIC_URL is http://, which Plivo accepts for "
            "neither the answer URL nor the media stream. Using https:// instead."
        )
        url = "https://" + url[len("http://"):]
    elif not url.startswith("https://"):
        url = "https://" + url
    return url.rstrip("/")


class TunnelSupervisor:
    """Owns a quick-tunnel process and keeps it alive.

    A quick tunnel is dev-grade and can exit at any time, which kills the public
    URL. The supervisor restarts it with backoff and reports the new URL through
    ``on_new_url`` so the caller can re-wire Plivo. Production deployments set a
    stable public URL and never construct this.
    """

    def __init__(self, port: int, on_new_url=None) -> None:
        self.port = port
        self.on_new_url = on_new_url
        self.url: Optional[str] = None
        self._proc: Optional[Any] = None
        self._watch: Optional[Any] = None
        self._stopping = False

    async def start(self) -> Optional[str]:
        self.url, self._proc = await _launch_tunnel(self.port)
        if self.url:
            self._watch = asyncio.create_task(self._supervise())
        return self.url

    async def _supervise(self) -> None:
        delay = 5.0
        while not self._stopping:
            proc = self._proc
            if proc is None:
                return
            await proc.wait()
            if self._stopping:
                return
            logger.warning(
                "[plivo_voice] quick tunnel exited (rc=%s); restarting in %.0fs",
                proc.returncode, delay,
            )
            await asyncio.sleep(delay)
            if self._stopping:
                return
            url, new_proc = await _launch_tunnel(self.port)
            if not url:
                delay = min(delay * 2, 120.0)
                continue
            delay = 5.0
            terminate_tunnel(self._proc)  # retire the exited process's drain task
            self.url, self._proc = url, new_proc
            logger.info("[plivo_voice] quick tunnel restarted: %s", url)
            if self.on_new_url is not None:
                try:
                    await self.on_new_url(url)
                except Exception as exc:  # pragma: no cover - re-wire failure
                    logger.error("[plivo_voice] re-wiring after tunnel restart failed: %s", exc)

    async def stop(self) -> None:
        self._stopping = True
        if self._watch is not None and not self._watch.done():
            self._watch.cancel()
            with contextlib.suppress(BaseException):
                await self._watch
        terminate_tunnel(self._proc)
        self._proc = None


def configured_public_base() -> Optional[str]:
    """The operator-configured public base, normalised, or None if there is none.

    Reads environment only, so it is cheap enough for ``connect()``, unlike the
    tunnel path below.
    """
    configured = env("PLIVO_VOICE_PUBLIC_URL")
    if configured:
        base = _normalize_base(configured)
        logger.info("[plivo_voice] public URL (configured): %s", base)
        return base
    return None


async def resolve_public_base(port: int) -> Tuple[Optional[str], Optional[Any]]:
    """Resolve the public https base URL. Returns (base_url, tunnel_process).

    ``tunnel_process`` is non-None only when a quick tunnel was spawned; the
    caller owns terminating it on disconnect. Spawning one can mean downloading
    cloudflared first, so this belongs in a background task.
    """
    configured = configured_public_base()
    if configured:
        return configured, None

    supervisor = TunnelSupervisor(port)
    url = await supervisor.start()
    if not url:
        return None, None
    return url, supervisor


# Stderr drain tasks keyed by the id of the process they follow. Cleared by
# terminate_tunnel, which is the only supported way to stop a tunnel.
_DRAIN_TASKS: Dict[int, Any] = {}


async def _launch_tunnel(port: int) -> Tuple[Optional[str], Optional[Any]]:
    """Launch a Cloudflare quick tunnel and read back its assigned URL."""
    binary = await ensure_cloudflared()
    if not binary:
        logger.error(
            "[plivo_voice] cloudflared unavailable and no public URL configured. "
            "Set PLIVO_VOICE_PUBLIC_URL to a public host."
        )
        return None, None
    try:
        proc = await asyncio.create_subprocess_exec(
            binary, "tunnel", "--url", f"http://127.0.0.1:{port}",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError:
        logger.error("[plivo_voice] cloudflared at %s could not be executed", binary)
        return None, None

    async def _read_url() -> Optional[str]:
        while True:
            line = await proc.stderr.readline()  # type: ignore[union-attr]
            if not line:
                return None
            m = _TUNNEL_URL_RE.search(line.decode(errors="replace"))
            if m:
                return m.group(0)

    try:
        url = await asyncio.wait_for(_read_url(), timeout=20)
    except asyncio.TimeoutError:
        url = None
    except BaseException:
        # Cancelled mid-launch, e.g. a disconnect during startup. Nothing else
        # can reach this process yet, so it would linger unowned.
        terminate_tunnel(proc)
        raise
    if not url:
        logger.error("[plivo_voice] quick tunnel did not report a URL; terminating it")
        terminate_tunnel(proc)
        return None, None

    # Keep draining stderr so the tunnel never blocks on a full pipe. Exit is
    # handled by TunnelSupervisor, which restarts it. The task is registered
    # against its process: an untracked task can be garbage collected mid-await,
    # and one is spawned per tunnel restart, so without this they accumulate.
    async def _drain() -> None:
        while True:
            line = await proc.stderr.readline()  # type: ignore[union-attr]
            if not line:
                break

    _DRAIN_TASKS[id(proc)] = asyncio.create_task(_drain())
    logger.info("[plivo_voice] public URL (quick tunnel, testing-grade): %s", url)
    return url, proc


def terminate_tunnel(proc: Optional[Any]) -> None:
    """Terminate a tunnel process and cancel the task draining its stderr."""
    if proc is None:
        return
    drain = _DRAIN_TASKS.pop(id(proc), None)
    if drain is not None and not drain.done():
        drain.cancel()
    with contextlib.suppress(ProcessLookupError):  # already gone
        proc.terminate()


# What a probe of our own public URL can honestly conclude. The local resolver
# failing is not evidence about whether Plivo can reach us, so it has to be a
# third outcome rather than folded into failure.
REACH_VERIFIED = "verified"
REACH_UNRESOLVED = "unresolved"
REACH_UNREACHABLE = "unreachable"


PURPOSE_TTL_SECONDS = 300.0


def _purposes_path() -> Path:
    home = os.getenv("HERMES_HOME") or str(Path.home() / ".hermes")
    return Path(home) / "state" / "plivo_voice_call_purposes.json"


def record_call_purpose(call_uuid: str, purpose: str) -> None:
    """Note why a call was placed, for the answer webhook to pick up.

    On disk because the tool that places the call and the gateway that answers
    it are usually different processes, the tool commonly running inside a chat
    session. Keyed by the request UUID, which Plivo reports back as ``CallUUID``
    on the answer callback.

    Written after the call is placed, since the UUID does not exist before then.
    That leaves a race against a callee who answers within milliseconds, which
    ring time makes remote, and losing it costs the purpose rather than the call
    because an absent purpose falls back to a plain greeting.
    """
    if not (call_uuid and purpose):
        return
    try:
        path = _purposes_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - PURPOSE_TTL_SECONDS
        try:
            kept = {
                k: v for k, v in json.loads(path.read_text()).items()
                if isinstance(v, list) and len(v) == 2 and v[1] > cutoff
            }
        except (OSError, ValueError, AttributeError):
            kept = {}
        kept[call_uuid] = [purpose, time.time()]
        path.write_text(json.dumps(kept))
        path.chmod(0o600)
    except OSError as exc:
        logger.debug("[plivo_voice] could not record the call purpose: %s", exc)


def take_call_purpose(call_uuid: str) -> str:
    """The purpose recorded for this call, removed as it is read.

    Removed rather than left, so a redialled or reconnected leg cannot inherit
    an opening that was already spoken.
    """
    if not call_uuid:
        return ""
    try:
        path = _purposes_path()
        entries = json.loads(path.read_text())
        entry = entries.pop(call_uuid, None)
        path.write_text(json.dumps(entries))
        if not entry:
            return ""
        purpose, at = entry
        if at < time.time() - PURPOSE_TTL_SECONDS:
            return ""
        return str(purpose)
    except (OSError, ValueError, TypeError):
        return ""


async def probe_public_url(base_url: str, *, timeout: float = 10.0) -> str:
    """Fetch our own health route through the public URL and classify the result.

    DNS resolving and a tunnel process being alive are both weaker claims than a
    request completing, so the only direct test is a round trip from outside.

    The three outcomes are not interchangeable. A refused or timed-out
    connection to a hostname that resolved means the tunnel is not serving. A
    hostname that will not resolve *here* means only that this machine's
    resolver cannot answer, which is a local fault and says nothing about
    Plivo, who resolve the name with their own resolvers. Treating the second
    as unreachable disabled a plugin whose tunnel was serving HTTP 200.
    """
    import socket

    import aiohttp

    url = f"{_normalize_base(base_url)}{HEALTH_PATH}"
    try:
        async with (
            aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=timeout)) as http,
            http.get(url) as resp,
        ):
            if resp.status == 200:
                return REACH_VERIFIED
            logger.debug("[plivo_voice] %s answered HTTP %s", url, resp.status)
            return REACH_UNREACHABLE
    except Exception as exc:
        # Matched on the wrapped OSError rather than on the exception class,
        # because ClientConnectorDNSError only exists in newer aiohttp and the
        # plugin runs against whatever version Hermes has.
        if isinstance(getattr(exc, "os_error", None), socket.gaierror):
            logger.debug("[plivo_voice] %s does not resolve here: %s", url, exc)
            return REACH_UNRESOLVED
        logger.debug("[plivo_voice] %s not reachable: %s", url, exc)
        return REACH_UNREACHABLE


async def wait_for_public_url(
    base_url: str, *, attempts: int = 60, delay: float = 3.0
) -> str:
    """Poll until the public URL answers, then report what was established.

    Polling rather than probing once, because a new quick-tunnel hostname can
    take minutes to propagate and a single probe run straight after startup is
    the worst moment to ask.

    Runs in a background task, never inside ``connect()``, which the gateway
    caps at 30 seconds. Plivo validates the answer URL's domain when it is
    written, so this runs before provisioning is attempted.

    A verdict of unreachable is only returned when the hostname resolved at
    some point, since that is the case where a failure is really the tunnel's.
    """
    resolved_once = False
    for attempt in range(attempts):
        verdict = await probe_public_url(base_url)
        if verdict == REACH_VERIFIED:
            if attempt:
                logger.info(
                    "[plivo_voice] %s answered after %.0fs", base_url, attempt * delay,
                )
            return REACH_VERIFIED
        resolved_once = resolved_once or verdict == REACH_UNREACHABLE
        await asyncio.sleep(delay)
    logger.debug(
        "[plivo_voice] %s did not answer within %.0fs", base_url, attempts * delay,
    )
    return REACH_UNREACHABLE if resolved_once else REACH_UNRESOLVED


def auto_wire_enabled() -> bool:
    """Whether startup provisioning is turned on. One place reads the flag."""
    return env("PLIVO_VOICE_AUTO_WIRE", "true").lower() not in ("false", "0", "no")


async def auto_wire(base_url: str) -> bool:
    """Point the Plivo side at this plugin. Idempotent; safe to run every start.

    find-or-create the application ``hermes-plivo-voice-<number>`` (keyed by
    the digits-only phone number) → ensure its answer_url is
    ``<base>/plivo/voice/answer`` → ensure the configured phone number is
    attached to it. Skips (with a log) when disabled or credentials/number are
    missing — inbound still works if the operator wired Plivo manually.
    """
    if not auto_wire_enabled():
        logger.info("[plivo_voice] auto-wire disabled (PLIVO_VOICE_AUTO_WIRE=false)")
        return False
    auth_id = _get_scoped_secret("PLIVO_AUTH_ID", "") or ""
    auth_token = _get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
    number = env("PLIVO_PHONE_NUMBER").lstrip("+")
    if not (auth_id and auth_token and number):
        logger.warning(
            "[plivo_voice] auto-wire skipped: PLIVO_AUTH_ID / PLIVO_AUTH_TOKEN / "
            "PLIVO_PHONE_NUMBER not all set. Wire the number's answer_url manually to %s%s",
            base_url, ANSWER_PATH,
        )
        return False

    import aiohttp

    answer_url = f"{base_url}{ANSWER_PATH}"
    app_name = app_name_for(number)
    acct = f"{API_BASE}/{auth_id}"
    auth = aiohttp.BasicAuth(auth_id, auth_token)
    try:
        async with aiohttp.ClientSession(auth=auth) as http:
            # 1. find-or-create the application. Plivo paginates the list
            # (20 per page), so page through it until the app is found or the
            # pages run out; a single read would miss an app beyond page one
            # and create a duplicate on every start.
            app_id = None
            app_answer = None
            limit = 20
            offset = 0
            while True:
                async with http.get(
                    f"{acct}/Application/", params={"limit": limit, "offset": offset}
                ) as r:
                    data = await r.json()
                objects = data.get("objects") or []
                for app in objects:
                    if app.get("app_name") == app_name:
                        app_id = str(app.get("app_id"))
                        app_answer = app.get("answer_url")
                        break
                meta = data.get("meta") or {}
                if app_id is not None or not meta.get("next") or not objects:
                    break
                offset += limit
            if app_id is None:
                created = None
                for attempt in range(3):
                    async with http.post(
                        f"{acct}/Application/",
                        json={"app_name": app_name, "answer_url": answer_url, "answer_method": "POST"},
                    ) as r:
                        created = await r.json()
                        status = r.status
                    if status in (200, 201):
                        break
                    # DNS propagation race on a fresh tunnel hostname: Plivo
                    # validates the URL's domain, so back off and retry.
                    if "valid url" in str(created).lower() and attempt < 2:
                        logger.info("[plivo_voice] auto-wire: URL not accepted yet, retrying in 10s")
                        await asyncio.sleep(10)
                        continue
                    logger.error("[plivo_voice] auto-wire: app create failed: %s", created)
                    return False
                else:
                    logger.error("[plivo_voice] auto-wire: app create failed after retries: %s", created)
                    return False
                app_id = str(created.get("app_id"))
                logger.info("[plivo_voice] auto-wire: created application %s", app_id)
            elif app_answer != answer_url:
                async with http.post(
                    f"{acct}/Application/{app_id}/",
                    json={"answer_url": answer_url, "answer_method": "POST"},
                ) as r:
                    body = await r.text()
                    status = r.status
                if status not in (200, 201, 202, 204):
                    logger.error(
                        "[plivo_voice] auto-wire: could not point application %s at %s "
                        "(HTTP %s: %.200s)", app_id, answer_url, status, body,
                    )
                    return False
                logger.info("[plivo_voice] auto-wire: answer_url updated -> %s", answer_url)
            # 2. ensure the number is attached to the application
            async with http.get(f"{acct}/Number/{number}/") as r:
                num = await r.json()
            if r.status != 200:
                logger.error("[plivo_voice] auto-wire: number %s not found on this account", number)
                return False
            current_app = str(num.get("application") or "").rstrip("/").split("/")[-1]
            if current_app and current_app != app_id:
                # The number already answers through a different application.
                # Repointing it silently would break whatever that application
                # serves, on every gateway start, with no record of what it was.
                # Refuse and say exactly how to proceed.
                owned = await _app_is_ours(http, acct, current_app)
                if not owned:
                    logger.error(
                        "[plivo_voice] auto-wire stopped: number %s already answers through "
                        "Plivo application %s, which this plugin did not create. Reassigning it "
                        "would break whatever that application serves. Either detach the number "
                        "from that application in the Plivo console and restart, or set "
                        "PLIVO_VOICE_AUTO_WIRE=false and point the application's answer_url at "
                        "%s yourself.",
                        number, current_app, answer_url,
                    )
                    return False
                logger.info(
                    "[plivo_voice] auto-wire: moving number %s from application %s (also this "
                    "plugin's) to %s", number, current_app, app_id,
                )
            if current_app != app_id:
                async with http.post(f"{acct}/Number/{number}/", json={"app_id": app_id}) as r:
                    body = await r.text()
                    status = r.status
                if status not in (200, 201, 202, 204):
                    logger.error(
                        "[plivo_voice] auto-wire: could not attach number %s to application %s "
                        "(HTTP %s: %.200s)", number, app_id, status, body,
                    )
                    return False
                logger.info("[plivo_voice] auto-wire: number %s attached to app %s", number, app_id)
            logger.info("[plivo_voice] auto-wire complete: calls to +%s -> %s", number, answer_url)
            return True
    except Exception as exc:
        if "401" in str(exc) or "403" in str(exc):
            logger.error(
                "[plivo_voice] Plivo rejected the credentials, so nothing was "
                "configured. Check PLIVO_AUTH_ID and PLIVO_AUTH_TOKEN against "
                "https://cx.plivo.com and restart."
            )
        else:
            logger.error(
                "[plivo_voice] auto-wire failed (%s) — wire Plivo manually to %s",
                exc, answer_url,
            )
        return False


async def answer_url_from_plivo() -> str:
    """The answer URL Plivo already holds for our number, or empty.

    Preferred over the locally recorded copy, because it is what Plivo actually
    fetches for an inbound call and cannot be edited by anything with write
    access to this machine. That matters: an answer URL is where a call's audio
    is sent, so a tampered one redirects the conversation rather than breaking
    it, and a broken redirect is at least obvious.

    A wrong value here cannot hide either, since inbound would be broken by the
    same wrongness.
    """
    auth_id = _get_scoped_secret("PLIVO_AUTH_ID", "") or ""
    auth_token = _get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
    number = (_get_scoped_secret("PLIVO_PHONE_NUMBER", "") or "").strip()
    if not (auth_id and auth_token and number):
        return ""
    import aiohttp

    app_name = app_name_for(number)
    acct = f"{API_BASE}/{auth_id}"
    try:
        async with aiohttp.ClientSession(
            auth=aiohttp.BasicAuth(auth_id, auth_token),
            timeout=aiohttp.ClientTimeout(total=10),
        ) as http:
            limit, offset = 20, 0
            while True:
                async with http.get(
                    f"{acct}/Application/", params={"limit": limit, "offset": offset}
                ) as r:
                    data = await r.json()
                for app in data.get("objects") or []:
                    if app.get("app_name") == app_name:
                        return str(app.get("answer_url") or "")
                meta = data.get("meta") or {}
                if not meta.get("next") or not (data.get("objects") or []):
                    return ""
                offset += limit
    except Exception as exc:
        logger.debug("[plivo_voice] could not read the answer URL from Plivo: %s", exc)
        return ""


async def place_call(
    to: str, answer_url: str, *, from_number: str = ""
) -> Optional[str]:
    """Ring *to* and hand the answered call to our own answer webhook.

    The same webhook that serves inbound calls, so an answered outbound call
    joins the identical media stream, endpointer and turn loop. Nothing about
    the conversation differs once the leg is up, which is why two-way outbound
    needs no second pipeline.

    Returns Plivo's request UUID, or None when the request was refused. A
    refusal is the normal answer where the account has no route to the
    destination, so it is logged rather than raised.
    """
    auth_id = _get_scoped_secret("PLIVO_AUTH_ID", "") or ""
    auth_token = _get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
    src = from_number or (_get_scoped_secret("PLIVO_PHONE_NUMBER", "") or "")
    if not (auth_id and auth_token and src and to):
        logger.error(
            "[plivo_voice] cannot place a call without credentials, a source "
            "number and a destination"
        )
        return None
    import aiohttp

    url = f"{API_BASE}/{auth_id}/Call/"
    payload = {
        "from": src.lstrip("+"),
        "to": to.lstrip("+"),
        "answer_url": answer_url,
        "answer_method": "POST",
    }
    try:
        async with (
            aiohttp.ClientSession(auth=aiohttp.BasicAuth(auth_id, auth_token)) as http,
            http.post(url, json=payload) as r,
        ):
            body = await r.text()
            if r.status in (200, 201, 202):
                try:
                    uuid = (await r.json())["request_uuid"]
                except Exception:
                    uuid = ""
                logger.info(
                    "[plivo_voice] placed a call to %s (request %s)",
                    _loggable(to), uuid,
                )
                return uuid or ""
            logger.error(
                "[plivo_voice] Plivo refused the call to %s with %s: %.300s",
                _loggable(to), r.status, body,
            )
            return None
    except Exception as exc:
        logger.error(
            "[plivo_voice] placing a call to %s failed: %s", _loggable(to), exc
        )
        return None


async def hangup_call(call_uuid: str) -> bool:
    """End a live call through Plivo's API.

    A call otherwise stays up until the caller hangs up, and the answer document
    asks Plivo to keep it alive so a transient stream failure does not drop it.
    That combination means an abandoned call would keep billing, so the plugin
    ends calls it considers finished.
    """
    auth_id = _get_scoped_secret("PLIVO_AUTH_ID", "") or ""
    auth_token = _get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
    if not (auth_id and auth_token and call_uuid):
        return False
    import aiohttp

    url = f"{API_BASE}/{auth_id}/Call/{call_uuid}/"
    try:
        async with (
            aiohttp.ClientSession(auth=aiohttp.BasicAuth(auth_id, auth_token)) as http,
            http.delete(url) as r,
        ):
                if r.status in (200, 202, 204):
                    logger.info("[plivo_voice] hung up call %s", call_uuid)
                    return True
                if r.status == 404:
                    # Already over, which is the outcome we wanted. Common when
                    # the caller hung up and Plivo closed the socket first.
                    logger.debug("[plivo_voice] call %s had already ended", call_uuid)
                    return True
                body = await r.text()
                logger.warning(
                    "[plivo_voice] hangup for %s returned %s: %.120s", call_uuid, r.status, body
                )
                return False
    except Exception as exc:
        logger.error("[plivo_voice] hangup for %s failed: %s", call_uuid, exc)
        return False

async def unwire() -> bool:
    """Detach the number from this plugin's application and clear its answer URL.

    Provisioning runs on connect and has no counterpart, so uninstalling the
    plugin leaves Plivo still pointing at a gateway that no longer exists. Every
    call then reaches a dead URL, and the next plugin to want that number is
    refused because an application it did not create holds it.

    Only touches an application this plugin created, so a number wired elsewhere
    is left alone.
    """
    auth_id = _get_scoped_secret("PLIVO_AUTH_ID", "") or ""
    auth_token = _get_scoped_secret("PLIVO_AUTH_TOKEN", "") or ""
    number = (_get_scoped_secret("PLIVO_PHONE_NUMBER", "") or "").strip().lstrip("+")
    if not (auth_id and auth_token and number):
        logger.error("[plivo_voice] credentials and a phone number are needed to unwire")
        return False

    import aiohttp

    ours = app_name_for(number)
    async with aiohttp.ClientSession(auth=aiohttp.BasicAuth(auth_id, auth_token)) as http:
        async with http.get(f"{API_BASE}/{auth_id}/Application/?limit=20") as resp:
            apps = (await resp.json()).get("objects", [])
        app = next((a for a in apps if a.get("app_name") == ours), None)
        if app is None:
            logger.info("[plivo_voice] no application named %s, nothing to undo", ours)
            return True
        app_id = str(app.get("app_id"))

        async with http.get(f"{API_BASE}/{auth_id}/Number/{number}/") as resp:
            held_by = str((await resp.json()).get("application") or "")
        if app_id in held_by:
            async with http.post(
                f"{API_BASE}/{auth_id}/Number/{number}/", json={"app_id": ""}
            ) as resp:
                if resp.status >= 300:
                    logger.error(
                        "[plivo_voice] could not detach the number (HTTP %s)", resp.status
                    )
                    return False
            logger.info("[plivo_voice] detached +%s from %s", number, ours)
        else:
            logger.info("[plivo_voice] +%s is not on %s, left alone", number, ours)

        async with http.post(
            f"{API_BASE}/{auth_id}/Application/{app_id}/", json={"answer_url": ""}
        ) as resp:
            if resp.status >= 300:
                logger.warning(
                    "[plivo_voice] could not clear the answer URL (HTTP %s)", resp.status
                )
    logger.info("[plivo_voice] unwired. Re-running the gateway will configure it again.")
    return True
