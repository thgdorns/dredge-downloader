"""Suspend or shut down the machine.

``sleep_now`` is the Win32 call the power menu uses. ``SetSuspendState`` is
``Hibernate = FALSE`` for sleep (S3) instead of hibernation, ``ForceCritical =
TRUE`` lets it run without waiting for an application's veto, and
``DisableWakeEvent = FALSE`` leaves the wake sources alone so the machine can
still be woken normally.

``rundll32 powrprof.dll,SetSuspendState 0,1,0`` is the same call through the
shell, for when the API refuses (a policy, a missing privilege). ``shutdown_now``
uses ``shutdown.exe``. Both are started with ``CREATE_NO_WINDOW`` so no console
flashes up.

Nothing here is fatal: a failure returns ``False`` and Dredge keeps running.
"""

from __future__ import annotations

import subprocess
import sys


def sleep_now() -> bool:
    """Put the machine to sleep; ``False`` when this platform cannot."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes

        if ctypes.windll.powrprof.SetSuspendState(0, 1, 0):
            return True
    except (AttributeError, OSError):
        pass
    command = ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        code = subprocess.call(
            command, stdin=subprocess.DEVNULL, creationflags=flags
        )
    except OSError:
        return False
    return code == 0


def shutdown_now() -> bool:
    """Shut the machine down; ``False`` when this platform cannot.

    ``/f`` matches the sleep's ``ForceCritical``: the user picked this option,
    so an application's unsaved-work prompt must not hold the shutdown open.
    """
    if sys.platform != "win32":
        return False
    command = ["shutdown.exe", "/s", "/t", "0", "/f"]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        code = subprocess.call(
            command, stdin=subprocess.DEVNULL, creationflags=flags
        )
    except OSError:
        return False
    return code == 0
