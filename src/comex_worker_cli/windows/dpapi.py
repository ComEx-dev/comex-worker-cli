"""Real Windows DPAPI machine-scope protector via crypt32."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

from ..errors import ErrorCode, WorkerError

CRYPTPROTECT_LOCAL_MACHINE = 0x4
_CRED_MESSAGE = "DPAPI credential operation failed; re-run worker auth on the approved host."


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _make_blob(data: bytes) -> tuple[_DataBlob, ctypes.Array]:
    buffer = ctypes.create_string_buffer(data, len(data))
    blob = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
    return blob, buffer


def _read_blob(blob: _DataBlob) -> bytes:
    if not blob.pbData or blob.cbData == 0:
        return b""
    return ctypes.string_at(blob.pbData, blob.cbData)


class DpapiProtector:
    """Machine-scope DPAPI (flag 0x4) with no optional entropy."""

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, _CRED_MESSAGE)
        self._crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        self._kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self._crypt32.CryptProtectData.argtypes = [
            ctypes.POINTER(_DataBlob), wintypes.LPCWSTR, ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
        ]
        self._crypt32.CryptProtectData.restype = wintypes.BOOL
        self._crypt32.CryptUnprotectData.argtypes = [
            ctypes.POINTER(_DataBlob), ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(_DataBlob),
            ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(_DataBlob),
        ]
        self._crypt32.CryptUnprotectData.restype = wintypes.BOOL
        self._kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        self._kernel32.LocalFree.restype = ctypes.c_void_p

    def protect(self, plaintext: bytes, description: str) -> bytes:
        in_blob, _keep = _make_blob(plaintext)
        out_blob = _DataBlob()
        ok = self._crypt32.CryptProtectData(
            ctypes.byref(in_blob), description, None, None, None,
            CRYPTPROTECT_LOCAL_MACHINE, ctypes.byref(out_blob),
        )
        if not ok:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, _CRED_MESSAGE)
        try:
            return _read_blob(out_blob)
        finally:
            if out_blob.pbData:
                self._kernel32.LocalFree(out_blob.pbData)

    def unprotect(self, blob: bytes) -> bytes:
        in_blob, _keep = _make_blob(blob)
        out_blob = _DataBlob()
        ok = self._crypt32.CryptUnprotectData(
            ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob),
        )
        if not ok:
            raise WorkerError(ErrorCode.CREDENTIAL_ERROR, _CRED_MESSAGE)
        try:
            return _read_blob(out_blob)
        finally:
            if out_blob.pbData:
                self._kernel32.LocalFree(out_blob.pbData)
