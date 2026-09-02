"""Drive the Hermes gateway in-process, bypassing the CLI's self-re-exec/daemonize
wrapper (hermes_cli.gateway.run_gateway) that was causing the double-bind Errno 48
and parent_pid=1 SIGTERM loop. This calls the same coroutine the CLI ultimately
calls (gateway.run.start_gateway) but in a single, non-detached foreground process.
"""
import os
import sys
import asyncio
from pathlib import Path

os.environ.setdefault("HERMES_HOME", str(Path.home() / ".hermes"))

# Load ~/.hermes/.env so PLIVO_* creds + flags are present, matching the CLI.
env_path = Path(os.environ["HERMES_HOME"]) / ".env"
if env_path.exists():
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        # Do not clobber values already set in the process env (inline overrides win).
        os.environ.setdefault(k, v)

from gateway.run import start_gateway

print(f"[driver] pid={os.getpid()} starting gateway in-process (HERMES_HOME={os.environ['HERMES_HOME']})", flush=True)
try:
    ok = asyncio.run(start_gateway(replace=False))
    print(f"[driver] start_gateway returned {ok}", flush=True)
    sys.exit(0 if ok else 1)
except SystemExit as e:
    print(f"[driver] SystemExit {e.code}", flush=True)
    raise
except KeyboardInterrupt:
    print("[driver] KeyboardInterrupt", flush=True)
