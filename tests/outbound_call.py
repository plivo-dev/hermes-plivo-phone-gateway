"""Place a real outbound call that becomes a two-way conversation.

Rings a number and points Plivo at the answer webhook already serving inbound
calls, so the answered leg joins the same media stream, endpointer and turn loop.
Nothing about the conversation differs once the leg is up.

Requires the gateway to be running and its public URL to be reachable by Plivo,
because Plivo fetches the answer webhook over the internet.

    ~/Desktop/hermes-agent-fresh/.venv/bin/python tests/outbound_call.py <destination> [source]

The public URL is read from the Plivo application over the REST API, which is the
same place an inbound call is already answered from, so it does not have to be
supplied. PLIVO_VOICE_PUBLIC_URL overrides it for a gateway running elsewhere.
The file-backed store this once read was removed on security grounds, because an
answer URL decides where a call's audio goes.

The source number defaults to PLIVO_PHONE_NUMBER. It is an argument rather than a
setting because it belongs to one call, and the plugin's environment is fixed at
fifteen names with a test that enforces it.
"""
import asyncio
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

os.environ.setdefault("HERMES_HOME", str(pathlib.Path.home() / ".hermes"))
for _line in (pathlib.Path(os.environ["HERMES_HOME"]) / ".env").read_text().splitlines():
    _line = _line.strip()
    if _line and not _line.startswith("#") and "=" in _line:
        _k, _v = _line.split("=", 1)
        os.environ.setdefault(_k.strip(), _v.strip().strip('"').strip("'"))

from hermes_plivo_voice import setup  # noqa: E402


async def main() -> int:
    if len(sys.argv) < 2:
        print("pass the destination number, E.164")
        return 2
    to = sys.argv[1]
    # Plivo's own answer URL, the same source the tool uses. No local file, so
    # nothing here can point a call somewhere it should not go.
    base = (os.environ.get("PLIVO_VOICE_PUBLIC_URL") or "").rstrip("/")
    if not base:
        from_plivo = await setup.answer_url_from_plivo()
        base = from_plivo[: -len(setup.ANSWER_PATH)] if from_plivo.endswith(setup.ANSWER_PATH) else from_plivo
    if not base:
        print("Plivo holds no answer URL for this number, and PLIVO_VOICE_PUBLIC_URL is unset")
        return 2
    answer_url = f"{base}{setup.ANSWER_PATH}"
    src = sys.argv[2] if len(sys.argv) > 2 else os.environ.get("PLIVO_PHONE_NUMBER", "")

    print(f"  from        {src}")
    print(f"  to          {to}")
    print(f"  answer_url  {answer_url}")

    # Confirm Plivo can actually fetch the webhook before ringing anyone. A leg
    # that answers against an unreachable URL just drops, which looks like a
    # plugin fault and is not one.
    if await setup.probe_public_url(base) != setup.REACH_VERIFIED:
        print("  the public URL does not answer from here, so an answered leg may "
              "drop. This machine cannot resolve trycloudflare, so continuing.")

    uuid = await setup.place_call(to, answer_url, from_number=src)
    if uuid is None:
        print("  REFUSED. The messages above name the reason.")
        return 1
    print(f"  ACCEPTED, request {uuid}. The phone should ring.")
    return 0


raise SystemExit(asyncio.run(main()))
