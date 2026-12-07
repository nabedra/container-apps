"""Create a Windows profile temporary file with a protected ACL from creation."""

import os
from pathlib import Path
import sys
import uuid


def create_profile_file(directory: Path) -> tuple[int, str]:
    if sys.platform != "win32":
        raise OSError("the Windows profile writer requires Windows")

    import ctypes
    from ctypes import wintypes
    import msvcrt

    class SecurityAttributes(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("descriptor", wintypes.LPVOID),
            ("inheritable_handle", wintypes.BOOL),
        ]

    advapi = ctypes.WinDLL("advapi32", use_last_error=True)
    parse = advapi.ConvertStringSecurityDescriptorToSecurityDescriptorW
    parse.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(wintypes.LPVOID),
                      ctypes.POINTER(wintypes.DWORD)]
    parse.restype = wintypes.BOOL
    descriptor = wintypes.LPVOID()
    # Protected DACL with Full Access for the file owner, SYSTEM and Administrators.
    if not parse("D:P(A;;FA;;;OW)(A;;FA;;;SY)(A;;FA;;;BA)", 1, ctypes.byref(descriptor), None):
        raise ctypes.WinError(ctypes.get_last_error())

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateFileW
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(SecurityAttributes),
                       wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create.restype = wintypes.HANDLE
    free = kernel.LocalFree
    free.argtypes = [wintypes.HLOCAL]
    free.restype = wintypes.HLOCAL
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL

    path = str(directory / f".contexts-{uuid.uuid4().hex}")
    try:
        attributes = SecurityAttributes(ctypes.sizeof(SecurityAttributes), descriptor, False)
        handle = create(path, 0x40000000, 0, ctypes.byref(attributes), 1, 0x80, None)
        if handle == wintypes.HANDLE(-1).value:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            return msvcrt.open_osfhandle(handle, os.O_WRONLY | os.O_BINARY), path
        except OSError:
            close(handle)
            Path(path).unlink(missing_ok=True)
            raise
    finally:
        free(descriptor)
