"""Paste text into Claude Desktop (or the active window): clipboard + Ctrl+V. Never presses Enter.

All WinAPI calls go through the `_api` object so tests can replace it.
"""

from __future__ import annotations

import ctypes
import ntpath
import threading
import time
from ctypes import wintypes
from typing import Callable

from .errors import InsertError

MSG_NO_CLAUDE = "Claude Desktop не найден — перевод в буфере обмена"
MSG_CLIPBOARD_BUSY = "Буфер обмена занят другой программой — попробуйте ещё раз"

CLAUDE_EXE = "claude.exe"
FOCUS_DELAY = 0.25        # after activation, before Ctrl+V
RESTORE_DELAY = 0.7       # after Ctrl+V, before restoring the previous clipboard text
MODIFIER_WAIT = 2.0       # max wait for the user to release hotkey modifiers
MODIFIERS = ("ctrl", "alt", "shift", "windows")


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def _schedule(delay: float, fn: Callable[[], None]) -> None:
    t = threading.Timer(delay, fn)
    t.daemon = True
    t.start()


class _WinApi:
    """Thin ctypes wrapper. Created lazily: methods touch user32/kernel32 only when called."""

    CF_UNICODETEXT = 13
    GMEM_MOVEABLE = 0x0002
    SW_RESTORE = 9
    GW_OWNER = 4
    MOUSEEVENTF_MOVE = 0x0001
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def __init__(self):
        self._u = None
        self._k = None

    @property
    def user32(self):
        if self._u is None:
            u = ctypes.WinDLL("user32", use_last_error=True)
            u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
            u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            u.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
            u.GetWindow.restype = wintypes.HWND
            u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            u.GetWindowThreadProcessId.restype = wintypes.DWORD
            u.IsWindowVisible.argtypes = [wintypes.HWND]
            u.IsIconic.argtypes = [wintypes.HWND]
            u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            u.SetForegroundWindow.argtypes = [wintypes.HWND]
            u.BringWindowToTop.argtypes = [wintypes.HWND]
            u.GetForegroundWindow.restype = wintypes.HWND
            u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
            u.OpenClipboard.argtypes = [wintypes.HWND]
            u.GetClipboardData.argtypes = [wintypes.UINT]
            u.GetClipboardData.restype = wintypes.HANDLE
            u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
            u.SetClipboardData.restype = wintypes.HANDLE
            u.mouse_event.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
            self._u = u
        return self._u

    @property
    def kernel32(self):
        if self._k is None:
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k.OpenProcess.restype = wintypes.HANDLE
            k.CloseHandle.argtypes = [wintypes.HANDLE]
            k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                     ctypes.POINTER(wintypes.DWORD)]
            k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
            k.GlobalAlloc.restype = wintypes.HGLOBAL
            k.GlobalLock.argtypes = [wintypes.HGLOBAL]
            k.GlobalLock.restype = ctypes.c_void_p
            k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            k.GlobalFree.argtypes = [wintypes.HGLOBAL]
            k.GlobalFree.restype = wintypes.HGLOBAL
            self._k = k
        return self._k

    # --- windows ---
    def enum_windows(self) -> list[int]:
        found: list[int] = []
        proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, _lparam):
            found.append(int(hwnd or 0))
            return True

        self.user32.EnumWindows(proc(cb), 0)
        return found

    def is_visible(self, hwnd: int) -> bool:
        return bool(self.user32.IsWindowVisible(hwnd))

    def get_title(self, hwnd: int) -> str:
        n = self.user32.GetWindowTextLengthW(hwnd)
        if n <= 0:
            return ""
        buf = ctypes.create_unicode_buffer(n + 1)
        self.user32.GetWindowTextW(hwnd, buf, n + 1)
        return buf.value

    def get_owner(self, hwnd: int) -> int:
        return int(self.user32.GetWindow(hwnd, self.GW_OWNER) or 0)

    def get_pid(self, hwnd: int) -> int:
        pid = wintypes.DWORD(0)
        self.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return int(pid.value)

    def process_image(self, pid: int) -> str | None:
        h = self.kernel32.OpenProcess(self.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            return None
        try:
            size = wintypes.DWORD(1024)
            buf = ctypes.create_unicode_buffer(size.value)
            if not self.kernel32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return None
            return buf.value
        finally:
            self.kernel32.CloseHandle(h)

    def window_area(self, hwnd: int) -> int:
        r = wintypes.RECT()
        if not self.user32.GetWindowRect(hwnd, ctypes.byref(r)):
            return 0
        return max(0, r.right - r.left) * max(0, r.bottom - r.top)

    # --- focus ---
    def is_iconic(self, hwnd: int) -> bool:
        return bool(self.user32.IsIconic(hwnd))

    def restore(self, hwnd: int) -> None:
        self.user32.ShowWindow(hwnd, self.SW_RESTORE)

    def input_nudge(self) -> None:
        # Windows lets the process that sent the last input event change the foreground window.
        # A zero mouse move: an Alt tap did the same but opened Claude's menu (Alt alone = menu bar).
        self.user32.mouse_event(self.MOUSEEVENTF_MOVE, 0, 0, 0, 0)

    def set_foreground(self, hwnd: int) -> bool:
        self.user32.BringWindowToTop(hwnd)
        return bool(self.user32.SetForegroundWindow(hwnd))

    def get_foreground(self) -> int:
        return int(self.user32.GetForegroundWindow() or 0)

    # --- clipboard ---
    def open_clipboard(self) -> bool:
        return bool(self.user32.OpenClipboard(None))

    def close_clipboard(self) -> None:
        self.user32.CloseClipboard()

    def empty_clipboard(self) -> None:
        self.user32.EmptyClipboard()

    def get_unicode(self) -> str | None:
        h = self.user32.GetClipboardData(self.CF_UNICODETEXT)
        if not h:
            return None
        p = self.kernel32.GlobalLock(h)
        if not p:
            return None
        try:
            return ctypes.wstring_at(p)
        finally:
            self.kernel32.GlobalUnlock(h)

    def set_unicode(self, text: str) -> None:
        data = ctypes.create_unicode_buffer(text)
        size = ctypes.sizeof(data)
        h = self.kernel32.GlobalAlloc(self.GMEM_MOVEABLE, size)
        if not h:
            raise InsertError(MSG_CLIPBOARD_BUSY)
        p = self.kernel32.GlobalLock(h)
        if not p:
            self.kernel32.GlobalFree(h)
            raise InsertError(MSG_CLIPBOARD_BUSY)
        ctypes.memmove(p, data, size)
        self.kernel32.GlobalUnlock(h)
        if not self.user32.SetClipboardData(self.CF_UNICODETEXT, h):
            self.kernel32.GlobalFree(h)   # ownership passes to the system only on success
            raise InsertError(MSG_CLIPBOARD_BUSY)


_api = _WinApi()


def find_claude_window() -> int | None:
    best: tuple[int, int] | None = None   # (area, hwnd)
    exe_cache: dict[int, str] = {}
    for hwnd in _api.enum_windows():
        if not hwnd or not _api.is_visible(hwnd) or _api.get_owner(hwnd):
            continue
        if not _api.get_title(hwnd):
            continue
        pid = _api.get_pid(hwnd)
        if pid not in exe_cache:
            exe_cache[pid] = _api.process_image(pid) or ""
        if ntpath.basename(exe_cache[pid]).lower() != CLAUDE_EXE:
            continue
        area = _api.window_area(hwnd)
        if best is None or area > best[0]:
            best = (area, hwnd)
    return best[1] if best else None


def focus_window(hwnd: int) -> bool:
    if _api.is_iconic(hwnd):
        _api.restore(hwnd)
    if _api.get_foreground() == hwnd:
        return True
    for attempt in range(4):
        if attempt:                   # the first try needs no trick when our input bar has the focus
            _api.input_nudge()
        _api.set_foreground(hwnd)
        if _api.get_foreground() == hwnd:
            return True
        _sleep(0.05)
    return False


def _open_clipboard() -> None:
    for _ in range(20):
        if _api.open_clipboard():
            return
        _sleep(0.03)
    raise InsertError(MSG_CLIPBOARD_BUSY)


def get_clipboard_text() -> str | None:
    try:
        _open_clipboard()
    except InsertError:
        return None
    try:
        return _api.get_unicode()
    finally:
        _api.close_clipboard()


def set_clipboard_text(text: str) -> None:
    _open_clipboard()
    try:
        _api.empty_clipboard()
        _api.set_unicode(text)
    finally:
        _api.close_clipboard()


def _wait_modifiers_released(keyboard) -> None:
    """Otherwise Claude would receive Ctrl+Alt+V while the hotkey is still held."""
    deadline = time.monotonic() + MODIFIER_WAIT
    while time.monotonic() < deadline:
        try:
            held = any(keyboard.is_pressed(k) for k in MODIFIERS)
        except Exception:
            return
        if not held:
            return
        _sleep(0.03)


def _focus_prompt(hwnd: int) -> str:
    """Seam for tests: move the focus into the open session's message box (UI Automation)."""
    from .prompt_focus import focus_claude_prompt
    return focus_claude_prompt(hwnd)


def insert_text(text: str, target: str = "claude", restore_clipboard: bool = True) -> None:
    import keyboard

    previous = get_clipboard_text() if restore_clipboard else None
    set_clipboard_text(text)

    if target != "active":
        hwnd = find_claude_window()
        if hwnd is None:
            raise InsertError(MSG_NO_CLAUDE)
        _wait_modifiers_released(keyboard)
        if not focus_window(hwnd):
            raise InsertError("Не удалось переключиться на Claude Desktop — перевод в буфере обмена")
        _sleep(FOCUS_DELAY)
        try:
            _focus_prompt(hwnd)       # focus may sit in the file tree or terminal; never fails the paste
        except Exception:
            pass
    else:
        _wait_modifiers_released(keyboard)

    keyboard.send("ctrl+v")   # paste only, never Enter

    if restore_clipboard and previous is not None:
        def restore() -> None:
            try:
                if get_clipboard_text() == text:   # the user has not copied anything new
                    set_clipboard_text(previous)
            except Exception:
                pass
        _schedule(RESTORE_DELAY, restore)
