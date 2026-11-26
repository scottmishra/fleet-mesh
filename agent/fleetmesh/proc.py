"""Process questions, answered without spawning anything.

  1. Is PID N alive, and is it the same process a session file recorded (not a
     reused PID)?  Claude Code stores `procStart`: a Win32 FILETIME on Windows,
     and field 22 of /proc/<pid>/stat (start time in clock ticks) on Linux.
  2. What is my ancestor chain, so the CLI can tell which session ran it?
"""

from __future__ import annotations

import os
import sys

IS_WINDOWS = sys.platform == "win32"
IS_LINUX = sys.platform.startswith("linux")

if IS_WINDOWS:
    import ctypes
    from ctypes import wintypes

    _QUERY_LIMITED = 0x1000
    _STILL_ACTIVE = 259
    _ACCESS_DENIED = 5
    _SNAPPROCESS = 0x00000002
    _INVALID_HANDLE = ctypes.c_void_p(-1).value

    class _FILETIME(ctypes.Structure):
        _fields_ = [("lo", wintypes.DWORD), ("hi", wintypes.DWORD)]

    class _PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    _k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _k32.OpenProcess.restype = wintypes.HANDLE
    _k32.CloseHandle.argtypes = [wintypes.HANDLE]
    _k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _k32.GetProcessTimes.argtypes = [wintypes.HANDLE] + [ctypes.POINTER(_FILETIME)] * 4
    _k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]
    _k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESSENTRY32W)]


def _win_probe(pid: int):
    """(exists, creation_ticks or None)."""
    handle = _k32.OpenProcess(_QUERY_LIMITED, False, pid)
    if not handle:
        # Access denied still means the process exists.
        return ctypes.get_last_error() == _ACCESS_DENIED, None
    try:
        code = wintypes.DWORD()
        if _k32.GetExitCodeProcess(handle, ctypes.byref(code)) and code.value != _STILL_ACTIVE:
            return False, None
        times = [_FILETIME() for _ in range(4)]
        if not _k32.GetProcessTimes(handle, *[ctypes.byref(t) for t in times]):
            return True, None
        return True, (times[0].hi << 32) | times[0].lo
    finally:
        _k32.CloseHandle(handle)


def _linux_stat(pid: int):
    """Fields of /proc/<pid>/stat after the command name, or None."""
    try:
        with open("/proc/%d/stat" % pid, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return None
    # The command name is in parentheses and may itself contain spaces or ')'.
    return raw[raw.rfind(")") + 2:].split()


def pid_alive(pid: int, procstart: str = "") -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    procstart = str(procstart or "")
    if IS_WINDOWS:
        exists, ticks = _win_probe(pid)
        if not exists:
            return False
        if procstart.isdigit() and ticks is not None:
            return int(procstart) == ticks
        return True
    if IS_LINUX:
        fields = _linux_stat(pid)
        if fields is None:
            return False
        if procstart.isdigit() and len(fields) > 19:
            return fields[19] == procstart  # field 22: starttime
        return True
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parent_map() -> dict:
    parents = {}
    if IS_WINDOWS:
        snap = _k32.CreateToolhelp32Snapshot(_SNAPPROCESS, 0)
        if not snap or snap == _INVALID_HANDLE:
            return parents
        try:
            entry = _PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(_PROCESSENTRY32W)
            ok = _k32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                parents[entry.th32ProcessID] = entry.th32ParentProcessID
                ok = _k32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            _k32.CloseHandle(snap)
    return parents


def ancestors(pid=None, limit: int = 32) -> list:
    """This process's ancestors, nearest first (not including itself)."""
    chain = []
    current = os.getpid() if pid is None else pid
    if IS_WINDOWS:
        parents = _parent_map()
        seen = {current}
        while len(chain) < limit:
            parent = parents.get(current)
            if not parent or parent in seen:
                break
            chain.append(parent)
            seen.add(parent)
            current = parent
        return chain
    if IS_LINUX:
        while len(chain) < limit:
            fields = _linux_stat(current)
            if not fields or len(fields) < 2:
                break
            parent = int(fields[1])
            if parent <= 1:
                break
            chain.append(parent)
            current = parent
        return chain
    parent = os.getppid()
    return [parent] if parent > 1 else []
