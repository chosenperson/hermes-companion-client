"""Local, transient voice diagnostics. Only publish short state labels, never transcripts."""
from __future__ import annotations

import ctypes
import hashlib
import math
import mmap
import os
import struct
import threading
import time
from functools import lru_cache

from .voice_history import _path

_MARK = struct.Struct("<II")  # writer PID and sequence, odd while being updated
_BODY = struct.Struct("<dd128s288s")  # monotonic seconds, level, status and last decision
_SIZE = _MARK.size + _BODY.size
_STALE = 4.0
_FILE_MAP_READ = 4


def _tag(cfg):
    path = os.path.normcase(os.path.abspath(_path(cfg)))
    return "Local\\HermesVoiceStatus-v1-" + hashlib.sha256(path.encode()).hexdigest()


def _label(value, limit):
    return " ".join(value.replace("\0", "").split())[:limit].encode("utf-8")


class Publisher:
    """One voice process can publish from multiple threads. Diagnostics are best effort."""

    def __init__(self, cfg):
        self._lock = threading.Lock()
        self._seq = 0
        self._map = None
        try:
            self._map = mmap.mmap(-1, _SIZE, tagname=_tag(cfg), access=mmap.ACCESS_WRITE)
        except Exception:
            pass

    def update(self, status: str, detail: str, level: float):
        with self._lock:
            if self._map is None:
                return
            try:
                level = min(1.0, max(0.0, float(level)))
                body = _BODY.pack(time.monotonic(), level, _label(status, 32), _label(detail, 72))
                self._seq = (self._seq + 2) & 0xffffffff or 2
                pid = os.getpid()
                self._map[:_MARK.size] = _MARK.pack(pid, self._seq - 1)
                self._map[_MARK.size:] = body
                self._map[:_MARK.size] = _MARK.pack(pid, self._seq)
            except Exception:
                pass

    def close(self):
        with self._lock:
            if self._map is not None:
                self._map.close()
                self._map = None


@lru_cache(maxsize=1)
def _kernel():
    # Open an existing mapping only. mmap(..., ACCESS_READ) alone could create a
    # read-only mapping if the viewer starts before the voice process.
    from ctypes.wintypes import BOOL, DWORD, HANDLE, LPCWSTR, LPVOID

    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenFileMappingW.argtypes = (DWORD, BOOL, LPCWSTR)
    kernel.OpenFileMappingW.restype = HANDLE
    kernel.MapViewOfFile.argtypes = (HANDLE, DWORD, DWORD, DWORD, ctypes.c_size_t)
    kernel.MapViewOfFile.restype = LPVOID
    kernel.UnmapViewOfFile.argtypes = (LPVOID,)
    kernel.UnmapViewOfFile.restype = BOOL
    kernel.CloseHandle.argtypes = (HANDLE,)
    kernel.CloseHandle.restype = BOOL
    return kernel


def _snapshot(tag):
    kernel = _kernel()
    handle = kernel.OpenFileMappingW(_FILE_MAP_READ, False, tag)
    if not handle:
        return None
    try:
        address = kernel.MapViewOfFile(handle, _FILE_MAP_READ, 0, 0, _SIZE)
        if not address:
            return None
        try:
            for _ in range(3):
                mark = ctypes.string_at(address, _MARK.size)
                pid, seq = _MARK.unpack(mark)
                if pid and seq and not seq % 2:
                    body = ctypes.string_at(address + _MARK.size, _BODY.size)
                    if mark == ctypes.string_at(address, _MARK.size):
                        return _BODY.unpack(body)
        finally:
            kernel.UnmapViewOfFile(address)
    finally:
        kernel.CloseHandle(handle)
    return None


class Subscriber:
    """Read-only, without keeping an exited publisher's mapping alive."""

    def __init__(self, cfg):
        self._tag = _tag(cfg)
        self._last = None

    def read(self) -> tuple[str, str, float] | None:
        try:
            snapshot = _snapshot(self._tag)
            if snapshot:
                stamp, level, status, detail = snapshot
                status = status.rstrip(b"\0").decode("utf-8")
                detail = detail.rstrip(b"\0").decode("utf-8")
                if status and 0 <= level <= 1 and math.isfinite(stamp):
                    self._last = stamp, (status, detail, level)
        except Exception:
            pass
        if self._last and 0 <= time.monotonic() - self._last[0] < _STALE:
            return self._last[1]
        self._last = None
        return None
