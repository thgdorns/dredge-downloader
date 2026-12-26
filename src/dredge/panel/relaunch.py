"""Relaunch the web panel after the old panel process exits.

The header Restart button cannot start a replacement in-process: the old server
still holds the port until it exits. ``actions.restart_panel`` spawns this
one-shot helper detached; it waits for that pid to go away, starts the panel
again with the same root and port, and reopens the page.
"""

from __future__ import annotations

import argparse
import ctypes
import os
import socket
import subprocess
import sys
import time
import webbrowser
from pathlib import Path

_DETACHED = getattr(subprocess, "DETACHED_PROCESS", 0)
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
_STILL_ACTIVE = 259


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.OpenProcess.argtypes = [
            ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32,
        ]
        kernel32.GetExitCodeProcess.argtypes = [
            ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong),
        ]
        kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def _panel_command(root: Path, port: int) -> list[str]:
    exe = Path(sys.executable)
    if sys.platform == "win32":
        windowless = exe.with_name("pythonw.exe")
        if windowless.exists():
            exe = windowless
    return [
        str(exe), "-m", "dredge.panel.app",
        "--root", str(root), "--port", str(port), "--no-browser",
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=".")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--pid", type=int, default=0)
    parser.add_argument("--wait", type=float, default=20.0)
    args = parser.parse_args(argv)
    deadline = time.monotonic() + max(1.0, args.wait)
    while _pid_alive(args.pid) and time.monotonic() < deadline:
        time.sleep(0.2)
    deadline = time.monotonic() + max(1.0, args.wait)
    while _port_open(args.port) and time.monotonic() < deadline:
        time.sleep(0.2)
    root = Path(args.root)
    logs = root / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    flags = _DETACHED | _NO_WINDOW if sys.platform == "win32" else 0
    with (logs / "panel.log").open("a", encoding="utf-8") as log:
        subprocess.Popen(
            _panel_command(root, args.port),
            cwd=str(root),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            creationflags=flags,
            close_fds=True,
            start_new_session=sys.platform != "win32",
        )
    deadline = time.monotonic() + 20.0
    while not _port_open(args.port) and time.monotonic() < deadline:
        time.sleep(0.2)
    if _port_open(args.port):
        webbrowser.open(f"http://127.0.0.1:{args.port}/")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
