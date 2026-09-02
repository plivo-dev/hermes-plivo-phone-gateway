"""Real-time voice channel for Hermes Agent over Plivo.

A caller dials a Plivo number and holds a live two-way conversation with the
agent. This package provides the telephony transport only.
"""

from __future__ import annotations

__version__ = "0.1.0"


def register(ctx) -> None:
    """Register the Plivo voice platform. Imported lazily because the adapter
    imports ``gateway.*``, which only resolves inside a Hermes runtime."""
    from .adapter import register as _register

    _register(ctx)
