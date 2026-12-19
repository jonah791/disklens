"""Windows recycle-bin integration for DiskLens (contract: docs/architecture.md §4.8).

Uses ``SHFileOperationW`` with ``FOF_ALLOWUNDO`` (recycle instead of permanent
delete).  Each path is sent in its own call so one failure cannot poison the
rest of the batch.  No exception escapes: every input yields an item
``{"path", "status": "done"|"failed", "error": str|None}``.
"""
from __future__ import annotations

import ctypes
import os
from typing import Any

__all__ = ["send_to_recycle_bin"]

FO_DELETE = 3
FOF_SILENT = 0x0004
FOF_NOCONFIRMATION = 0x0010
FOF_ALLOWUNDO = 0x0040
FOF_NOCONFIRMMKDIR = 0x0200
FOF_NOERRORUI = 0x0400

_DELETE_FLAGS = (
    FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI | FOF_NOCONFIRMMKDIR
)

if os.name == "nt":  # pragma: no branch - module is Windows-targeted
    from ctypes import wintypes

    class SHFILEOPSTRUCTW(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("wFunc", wintypes.UINT),
            ("pFrom", ctypes.c_void_p),
            ("pTo", ctypes.c_void_p),
            ("fFlags", wintypes.WORD),
            ("fAnyOperationsAborted", wintypes.BOOL),
            ("hNameMappings", ctypes.c_void_p),
            ("lpszProgressTitle", wintypes.LPCWSTR),
        ]

    _shell32_func: Any = None
    _ole32: Any = None

    def _get_shell32():
        global _shell32_func
        if _shell32_func is None:
            lib = ctypes.WinDLL("shell32", use_last_error=True)
            func = lib.SHFileOperationW
            func.argtypes = [ctypes.POINTER(SHFILEOPSTRUCTW)]
            func.restype = ctypes.c_int
            _shell32_func = func
        return _shell32_func

    def _co_init() -> Any:
        global _ole32
        if _ole32 is None:
            ole32 = ctypes.WinDLL("ole32")
            ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
            ole32.CoInitializeEx.restype = ctypes.c_long
            ole32.CoUninitialize.argtypes = []
            ole32.CoUninitialize.restype = None
            _ole32 = ole32
        return _ole32


def _is_junction(path: str) -> bool:
    isjunction = getattr(os.path, "isjunction", None)
    if isjunction is None:
        return False
    try:
        return bool(isjunction(path))
    except OSError:
        return False


def _recycle_one(path: str) -> dict[str, Any]:
    item: dict[str, Any] = {"path": path, "status": "failed", "error": None}
    try:
        raw = os.fspath(path)
    except TypeError:
        item["error"] = "invalid path"
        return item
    if not raw:
        item["error"] = "empty path"
        return item

    orig = os.path.abspath(os.path.normpath(raw))
    drive, tail = os.path.splitdrive(orig)
    if drive and tail in ("", "\\", "/"):
        item["error"] = "refusing to recycle a drive root"
        return item
    if not os.path.lexists(orig):
        item["error"] = "not found"
        return item
    if os.path.islink(orig) or _is_junction(orig):
        item["error"] = "refusing to recycle a reparse point (symlink or junction)"
        return item

    # pFrom must be double-NUL terminated.  Size is in wchar_t units; allocate
    # generously (2 units per code point covers non-BMP paths) and leave the
    # tail zero-filled by ctypes.
    buf = ctypes.create_unicode_buffer(orig, len(orig) * 2 + 2)

    op = SHFILEOPSTRUCTW()
    op.hwnd = None
    op.wFunc = FO_DELETE
    op.pFrom = ctypes.cast(buf, ctypes.c_void_p)
    op.pTo = None
    op.fFlags = _DELETE_FLAGS
    op.fAnyOperationsAborted = False
    op.hNameMappings = None
    op.lpszProgressTitle = None

    ole32 = _co_init()
    hr = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
    com_owned = hr in (0, 1)  # S_OK / S_FALSE (RPC_E_CHANGED_MODE -> not ours)
    try:
        rc = int(_get_shell32()(ctypes.byref(op)))
    finally:
        if com_owned:
            ole32.CoUninitialize()

    gone = not os.path.lexists(orig)
    if rc == 0 and gone:
        item["status"] = "done"
        item["error"] = None
    elif rc == 0:
        item["error"] = "SHFileOperationW returned 0 but the path still exists"
    else:
        aborted = " (operation aborted)" if op.fAnyOperationsAborted else ""
        item["error"] = f"SHFileOperationW failed with code 0x{rc & 0xFFFFFFFF:X} ({rc}){aborted}"
    return item


def send_to_recycle_bin(paths: list[str]) -> list[dict[str, Any]]:
    """Send each path to the Windows recycle bin, one shell call per path."""
    if os.name != "nt":
        return [
            {"path": p, "status": "failed", "error": "recycle bin is only available on Windows"}
            for p in paths
        ]
    results: list[dict[str, Any]] = []
    for p in paths:
        try:
            results.append(_recycle_one(p))
        except Exception as exc:  # noqa: BLE001 - never raise from the trash layer
            results.append({"path": p, "status": "failed", "error": f"{type(exc).__name__}: {exc}"})
    return results
