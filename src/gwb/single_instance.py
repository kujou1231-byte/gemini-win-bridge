"""Single-instance helpers for the gwb server (W-09).

The server writes ``server.pid`` into the config directory; the CLI
reads it to report status, stop a running instance, or refuse a second
one.  The liveness probe is shared with the command tools (is a killed
task's process really gone?).
"""

from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path

from gwb.commands.signals import graceful_event

_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_WAIT_TIMEOUT = 0x102

#: Seconds stop_process waits for a killed pid to disappear.
_STOP_TIMEOUT_S = 3.0
#: Liveness poll interval inside that window.
_POLL_INTERVAL_S = 0.05

if sys.platform == "win32":
    _kernel32 = ctypes.WinDLL("kernel32")
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.OpenProcess.argtypes = [
        wintypes.DWORD,
        wintypes.BOOL,
        wintypes.DWORD,
    ]
    _kernel32.WaitForSingleObject.restype = wintypes.DWORD
    _kernel32.WaitForSingleObject.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
    ]
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def is_pid_alive(pid: int) -> bool:
    """True when a process with *pid* exists and has not exited yet.

    Windows: open the process and check its wait status —
    ``WAIT_TIMEOUT`` means the wait did not complete, so the process
    is still running.  ``SYNCHRONIZE`` must be
    requested on top of the query right, or ``WaitForSingleObject``
    fails with ``ERROR_ACCESS_DENIED`` on current Windows builds.
    Other platforms: the classic ``os.kill(pid, 0)`` probe, where a
    permission error still proves that the pid exists.
    """
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except PermissionError:
            return True
        except OSError:
            return False
        return True
    handle = _kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE, False, pid
    )
    if not handle:
        return False
    try:
        return _kernel32.WaitForSingleObject(handle, 0) == _WAIT_TIMEOUT
    finally:
        _kernel32.CloseHandle(handle)


def read_pid(path: Path) -> dict | None:
    """The server.pid record, or None when missing or corrupt.

    The record is one JSON object — ``{"pid": int, "port": int,
    "connect": str, "public_url": str | None, "started": float}`` —
    written by serve (Task 24).  A file that cannot be parsed is
    treated exactly like no file at all.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def write_pid(path: Path, info: dict) -> None:
    """Persist the single-instance record *info* to *path*."""
    Path(path).write_text(
        json.dumps(info, ensure_ascii=False) + "\n", encoding="utf-8"
    )


def clear_pid(path: Path) -> None:
    """Remove the pid file; a missing one is not an error."""
    try:
        Path(path).unlink()
    except FileNotFoundError:
        pass


def stop_process(pid: int) -> bool:
    """Stop the process tree rooted at *pid*; True once the pid is gone.

    Windows: ``taskkill /PID <pid> /T /F`` — the ``/T`` walk reaches the
    native children while the parent links are intact (the same
    mechanism as gwb.commands.terminate, minus the Job Object that
    only the runner can own).  The call never raises; success starts
    with a zero taskkill exit code.  Other platforms send SIGTERM —
    the constant comes from gwb.commands.signals so this module never
    touches the signal machinery itself (W-03).  Either way the pid is
    polled for at most three seconds, so a True return means
    is_pid_alive really reports False afterwards.
    """
    if sys.platform == "win32":
        try:
            proc = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                capture_output=True,
                check=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            killed = proc.returncode == 0
        except OSError:
            killed = False
    else:
        try:
            os.kill(pid, graceful_event())
            killed = True
        except OSError:
            killed = False
    if not killed:
        return False
    deadline = time.monotonic() + _STOP_TIMEOUT_S
    while time.monotonic() < deadline:
        if not is_pid_alive(pid):
            return True
        time.sleep(_POLL_INTERVAL_S)
    return not is_pid_alive(pid)
