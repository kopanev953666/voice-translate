"""Save everything on the clipboard (text, pictures, copied files…) and put it back later.

Reading a Claude reply presses Claude's own Copy button, which replaces the clipboard. Before that the program
saves each clipboard format that is stored as a plain memory block (text, HTML, DIB pictures, PNG, file lists,
and most formats of other programs) and restores them afterwards. Formats that are GDI handles (CF_BITMAP,
metafiles, palettes) are skipped: Windows makes CF_BITMAP from the saved DIB by itself.
"""

from __future__ import annotations

import ctypes
import logging
import time
from ctypes import wintypes

log = logging.getLogger(__name__)

GMEM_MOVEABLE = 0x0002
# not memory blocks: GDI handles, owner-drawn and private formats
SKIP = {2, 3, 9, 14, 0x0080, 0x0081, 0x0082, 0x0083, 0x008E}
MAX_TOTAL = 200 * 1024 * 1024          # do not copy more than this (a huge picture): give up instead


def _api():
    u = ctypes.WinDLL("user32", use_last_error=True)
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    u.OpenClipboard.argtypes = [wintypes.HWND]
    u.EnumClipboardFormats.argtypes = [wintypes.UINT]
    u.EnumClipboardFormats.restype = wintypes.UINT
    u.GetClipboardData.argtypes = [wintypes.UINT]
    u.GetClipboardData.restype = wintypes.HANDLE
    u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u.SetClipboardData.restype = wintypes.HANDLE
    k.GlobalSize.argtypes = [wintypes.HGLOBAL]
    k.GlobalSize.restype = ctypes.c_size_t
    k.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k.GlobalAlloc.restype = wintypes.HGLOBAL
    k.GlobalFree.argtypes = [wintypes.HGLOBAL]
    return u, k


def _open(u) -> bool:
    for _ in range(25):
        if u.OpenClipboard(None):
            return True
        time.sleep(0.03)
    return False


def skipped(fmt: int) -> bool:
    return fmt in SKIP or 0x0200 <= fmt <= 0x03FF      # private and GDI-object ranges


def save_all() -> list[tuple[int, bytes]] | None:
    """Every memory-block format on the clipboard, in clipboard order; None when the clipboard cannot be
    opened or holds too much. An empty list for an empty clipboard."""
    u, k = _api()
    if not _open(u):
        return None
    try:
        out: list[tuple[int, bytes]] = []
        total = 0
        fmt = u.EnumClipboardFormats(0)
        while fmt:
            if not skipped(fmt):
                h = u.GetClipboardData(fmt)
                if h:
                    size = k.GlobalSize(h)
                    p = k.GlobalLock(h) if size else None
                    if p:
                        try:
                            out.append((fmt, ctypes.string_at(p, size)))
                            total += size
                        finally:
                            k.GlobalUnlock(h)
                    if total > MAX_TOTAL:
                        log.warning("clipboard too large to save (%d bytes)", total)
                        return None
            fmt = u.EnumClipboardFormats(fmt)
        return out
    finally:
        u.CloseClipboard()


def restore_all(saved: list[tuple[int, bytes]]) -> bool:
    """Put the saved formats back (the clipboard is emptied first)."""
    u, k = _api()
    if not _open(u):
        return False
    try:
        u.EmptyClipboard()
        for fmt, data in saved:
            h = k.GlobalAlloc(GMEM_MOVEABLE, max(1, len(data)))
            if not h:
                continue
            p = k.GlobalLock(h)
            if not p:
                k.GlobalFree(h)
                continue
            ctypes.memmove(p, data, len(data))
            k.GlobalUnlock(h)
            if not u.SetClipboardData(fmt, h):
                k.GlobalFree(h)          # the clipboard did not take it: ours to free
        return True
    finally:
        u.CloseClipboard()
