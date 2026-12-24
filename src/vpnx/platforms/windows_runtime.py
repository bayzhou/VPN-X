"""WinINet, named pipes and Windows process lifetime management."""
import ctypes as C
from ctypes import wintypes
import io
from pathlib import Path
import re

import pywintypes
import win32api
import win32event
import win32file
import win32job
import win32pipe

from vpnx.core.catalog import VPNError


class PipeIO(io.RawIOBase):
    def __init__(self, path, timeout):
        if not re.fullmatch(r"\\\\\.\\pipe\\verge-mihomo[-a-zA-Z0-9_]*", path):
            raise VPNError("Clash Verge 的控制管道格式无效")
        self.timeout = timeout
        win32pipe.WaitNamedPipe(path, min(1500, int(timeout * 1000)))
        self.handle = win32file.CreateFile(
            path, 0xC0000000, 0, None, 3, 0x40000000, None)

    def readable(self):
        return True

    def _run(self, op, buffer):
        ov = pywintypes.OVERLAPPED()
        ov.hEvent = win32event.CreateEvent(None, True, False, None)
        try:
            status, _ = op(self.handle, buffer, ov)
            if status == 997 and win32event.WaitForSingleObject(
                    ov.hEvent, int(self.timeout*1000)) != win32event.WAIT_OBJECT_0:
                win32file.CancelIoEx(self.handle, ov)
                try:
                    win32file.GetOverlappedResult(self.handle, ov, True)
                except pywintypes.error:
                    pass
                raise TimeoutError()
            return win32file.GetOverlappedResult(self.handle, ov, True)
        finally:
            ov.hEvent.Close()

    def readinto(self, out):
        buf = win32file.AllocateReadBuffer(len(out))
        try:
            n = self._run(win32file.ReadFile, buf)
        except pywintypes.error as e:
            if e.winerror in (109, 232, 233):
                return 0
            raise
        out[:n] = memoryview(buf)[:n]
        return n

    def send(self, data):
        while data:
            n = self._run(win32file.WriteFile, data)
            if not n:
                raise OSError("pipe write failed")
            data = data[n:]

    def makefile(self, mode):
        return io.BufferedReader(self)

    def close(self):
        if not self.closed and hasattr(self, "handle"):
            self.handle.Close()
        super().close()


def pipe_server_executable(handle):
    kernel = C.WinDLL("kernel32", use_last_error=True)
    get_pid = kernel.GetNamedPipeServerProcessId
    get_pid.argtypes = (wintypes.HANDLE, C.POINTER(wintypes.ULONG))
    pid = wintypes.ULONG()
    if not get_pid(int(handle), C.byref(pid)):
        raise C.WinError(C.get_last_error())
    process = win32api.OpenProcess(0x1000, False, pid.value)
    try:
        query = kernel.QueryFullProcessImageNameW
        query.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                          C.POINTER(wintypes.DWORD))
        path = C.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if not query(int(process), 0, path, C.byref(size)):
            raise C.WinError(C.get_last_error())
        return Path(path.value).resolve()
    finally:
        process.Close()


class Value(C.Union):
    _fields_ = [("number", C.c_uint32), ("text", C.c_void_p), ("time", C.c_uint64)]


class Option(C.Structure):
    _fields_ = [("id", C.c_uint32), ("value", Value)]


class Options(C.Structure):
    _fields_ = [("size", C.c_uint32), ("connection", C.c_wchar_p), ("count", C.c_uint32),
                ("error", C.c_uint32), ("options", C.POINTER(Option))]


def win_proxy(values=None):
    """Read/set the LAN WinINet mode, server, bypass and PAC using native APIs."""
    lib = C.WinDLL("wininet", use_last_error=True)
    call = lib.InternetSetOptionW if values is not None else lib.InternetQueryOptionW
    options = (Option * 4)(*(Option(i) for i in range(1, 5)))
    prefs = Options(C.sizeof(Options), None, 4, 0, options)
    if values is not None:
        options[0].value.number = values[0]
        buffers = [C.create_unicode_buffer(s or "") for s in values[1:]]
        for opt, buf in zip(options[1:], buffers):
            opt.value.text = C.cast(buf, C.c_void_p)
        if not call(None, 75, C.byref(prefs), C.sizeof(prefs)):
            raise VPNError("无法设置 Windows 系统代理")
        lib.InternetSetOptionW(None, 39, None, 0)
        lib.InternetSetOptionW(None, 37, None, 0)
        return
    size = C.c_uint32(C.sizeof(prefs))
    if not call(None, 75, C.byref(prefs), C.byref(size)):
        raise VPNError("无法读取 Windows 系统代理")
    free = C.WinDLL("kernel32").GlobalFree
    free.argtypes = (C.c_void_p,)
    try:
        return [options[0].value.number] + [
            C.wstring_at(opt.value.text) if opt.value.text else "" for opt in options[1:]]
    finally:
        for opt in options[1:]:
            if opt.value.text:
                free(opt.value.text)


def attach_job(child):
    job = win32job.CreateJobObject(None, "")
    limits = win32job.QueryInformationJobObject(job, win32job.JobObjectExtendedLimitInformation)
    limits["BasicLimitInformation"]["LimitFlags"] |= win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    win32job.SetInformationJobObject(job, win32job.JobObjectExtendedLimitInformation, limits)
    process = win32api.OpenProcess(0x0101, False, child.pid)
    try:
        win32job.AssignProcessToJobObject(job, process)
    finally:
        process.Close()
    return job
