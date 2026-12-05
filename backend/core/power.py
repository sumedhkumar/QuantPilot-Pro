"""Keep Windows from idle-sleeping while auto-trading is on (the display may still turn off).

Uses SetThreadExecutionState with ES_CONTINUOUS | ES_SYSTEM_REQUIRED. The request belongs to the calling
thread, so call ``keep_awake`` from a long-lived thread (the asyncio event-loop thread). It does not
override closing the laptop lid or pressing the power button: those still sleep the machine.
"""
from __future__ import annotations

import logging
import sys

log = logging.getLogger("quantpilot.power")

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001

_state: bool | None = None


def keep_awake(on: bool) -> bool:
    """Request (or release) 'system required'. Returns True when the request is active."""
    global _state
    if sys.platform != "win32":
        return False
    if _state is on:
        return on
    try:
        import ctypes

        flags = ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if on else 0)
        ok = bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))  # type: ignore[attr-defined]
    except Exception:  # noqa: BLE001 - never break the desk over power management
        log.warning("Could not change the Windows sleep setting")
        return False
    if ok:
        _state = on
        log.info("Windows idle sleep %s while auto-trading", "blocked" if on else "allowed again")
    return ok and on
