"""Undo the Plivo configuration this plugin created.

Provisioning runs on connect and has no counterpart, so removing the plugin
leaves Plivo still pointing at a gateway that no longer answers. Run this first.

Invoked as ``python -m hermes_plivo_voice.unwire``.
"""
from __future__ import annotations

import asyncio
import sys

from . import setup
from .utils import load_hermes_env


def main() -> int:
    note = load_hermes_env()
    if note:
        print(f"  [warn] environment: {note}")
    if asyncio.run(setup.unwire()):
        print("  Plivo no longer points at this plugin.")
        return 0
    print("  Could not undo the Plivo configuration. Nothing was removed.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
