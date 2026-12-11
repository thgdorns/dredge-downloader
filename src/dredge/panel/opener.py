"""Open a run log's path with the OS, in front of the browser.

The panel is served over http, so a ``file://`` link cannot work; the click asks
the server to hand the path to the OS. That server is not the foreground
application, though, and Windows shows a plain ``os.startfile`` window behind the
browser. On Windows the path is launched through ``ShellExecuteEx`` and the new
top-level window is then raised explicitly. Elsewhere the old ``xdg-open`` /
``open`` behaviour stays.
"""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

_SEE_MASK_NOCLOSEPROCESS = 0x00000040
_SEE_MASK_NOASYNC = 0x00000100
_SW_SHOWNORMAL = 1
_SW_SHOW = 5
_SW_RESTORE = 9
_GW_OWNER = 4
_WAIT_SECONDS = 3.0


def open_path(target: Path) -> None:
    """Open ``target`` with its default application and bring it to the front."""
    if sys.platform != "win32":
        _open_elsewhere(target)
        return
    _open_windows(target)


def _open_elsewhere(target: Path) -> None:
    command = "open" if sys.platform == "darwin" else "xdg-open"
    subprocess.Popen([command, str(target)])


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("fMask", wintypes.ULONG),
        ("hwnd", wintypes.HWND),
        ("lpVerb", wintypes.LPCWSTR),
        ("lpFile", wintypes.LPCWSTR),
        ("lpParameters", wintypes.LPCWSTR),
        ("lpDirectory", wintypes.LPCWSTR),
        ("nShow", ctypes.c_int),
        ("hInstApp", wintypes.HINSTANCE),
        ("lpIDList", ctypes.c_void_p),
        ("lpClass", wintypes.LPCWSTR),
        ("hkeyClass", wintypes.HKEY),
        ("dwHotKey", wintypes.DWORD),
        ("hIcon", wintypes.HANDLE),
        ("hProcess", wintypes.HANDLE),
    ]


if sys.platform == "win32":
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
else:  # pragma: no cover - only the type name is needed off Windows
    _WNDENUMPROC = None

_APIS: tuple | None = None


def _apis():
    """The three DLLs, with the C prototypes ctypes cannot guess on 64-bit."""
    global _APIS
    if _APIS is not None:
        return _APIS
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32
    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
    user32.AttachThreadInput.restype = wintypes.BOOL
    user32.BringWindowToTop.argtypes = [wintypes.HWND]
    user32.BringWindowToTop.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    user32.EnumWindows.restype = wintypes.BOOL
    shell32.ShellExecuteExW.argtypes = [ctypes.POINTER(_SHELLEXECUTEINFOW)]
    shell32.ShellExecuteExW.restype = wintypes.BOOL
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    kernel32.GetProcessId.argtypes = [wintypes.HANDLE]
    kernel32.GetProcessId.restype = wintypes.DWORD
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    _APIS = (user32, kernel32, shell32)
    return _APIS


def _open_windows(target: Path) -> None:
    before = _visible_windows()
    pid = _shell_execute(target)
    window = _wait_for_window(before, pid)
    if window:
        _raise(window)


def _shell_execute(target: Path) -> int:
    """Launch the path and return the launcher's PID (0 when the shell reuses one)."""
    _user32, _kernel32, shell32 = _apis()
    info = _SHELLEXECUTEINFOW()
    info.cbSize = ctypes.sizeof(info)
    info.fMask = _SEE_MASK_NOCLOSEPROCESS | _SEE_MASK_NOASYNC
    info.lpVerb = "open"
    info.lpFile = str(target)
    info.nShow = _SW_SHOWNORMAL
    if not shell32.ShellExecuteExW(ctypes.byref(info)):
        # No association or the shell refused: keep the old behaviour (and error).
        os.startfile(str(target))
        return 0
    if not info.hProcess:
        return 0
    try:
        return int(ctypes.windll.kernel32.GetProcessId(info.hProcess))
    finally:
        ctypes.windll.kernel32.CloseHandle(info.hProcess)


def _visible_windows() -> set[int]:
    handles: set[int] = set()
    user32 = _apis()[0]

    def collect(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            handles.add(int(hwnd))
        return True

    user32.EnumWindows(_WNDENUMPROC(collect), 0)
    return handles


def _wait_for_window(before: set[int], pid: int) -> int | None:
    deadline = time.monotonic() + _WAIT_SECONDS
    fallback: int | None = None
    while True:
        new = _visible_windows() - before
        if pid:
            owned = [
                hwnd
                for hwnd in new
                if _window_pid(hwnd) == pid and _is_app_window(hwnd, titled=False)
            ]
            if owned:
                return owned[0]
        fresh = [hwnd for hwnd in new if _is_app_window(hwnd)]
        if fresh and fallback is None:
            # A launcher (UWP, DDE) may hand the file to another process, so the
            # PID can miss; a new titled top-level window is the application.
            fallback = fresh[0]
        if time.monotonic() >= deadline:
            return fallback
        time.sleep(0.05)


def _is_app_window(hwnd: int, *, titled: bool = True) -> bool:
    user32 = _apis()[0]
    if not user32.IsWindowVisible(hwnd):
        return False
    if user32.GetWindow(hwnd, _GW_OWNER):
        return False                     # a dialog, tooltip or splash, not the app
    return not titled or user32.GetWindowTextLengthW(hwnd) > 0


def _window_pid(hwnd: int) -> int:
    pid = wintypes.DWORD()
    _apis()[0].GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return int(pid.value)


def _raise(hwnd: int) -> None:
    """Put ``hwnd`` on top even though the panel is a background process.

    Windows normally refuses SetForegroundWindow to a process that does not own
    the foreground; attaching the input queues first is the standard way around
    that, and SwitchToThisWindow is the fallback when it is still refused.
    """
    user32, kernel32, _shell32 = _apis()
    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, _SW_RESTORE)
    else:
        user32.ShowWindow(hwnd, _SW_SHOW)
    foreground = user32.GetForegroundWindow()
    current = kernel32.GetCurrentThreadId()
    target_thread = user32.GetWindowThreadProcessId(hwnd, None)
    foreground_thread = (
        user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
    )
    attached: list[int] = []
    for thread in (foreground_thread, target_thread):
        if (
            thread
            and thread != current
            and thread not in attached
            and user32.AttachThreadInput(current, thread, True)
        ):
            attached.append(thread)
    try:
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        switch = getattr(user32, "SwitchToThisWindow", None)
        if switch:
            switch(hwnd, True)
    finally:
        for thread in attached:
            user32.AttachThreadInput(current, thread, False)
