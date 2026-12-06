"""Put the keyboard focus into the message box of the open Claude Desktop session before pasting.

After Claude is brought to the front, its focus may sit in the file tree, the terminal or a search field;
Ctrl+V would then land there. Windows UI Automation sees the session's message box as an Edit element
whose class contains "ProseMirror" (its name is a localised label, so it is not used).
"""

from __future__ import annotations

import logging
import time

log = logging.getLogger(__name__)

PROMPT_CLASS = "ProseMirror"
SEARCH_TIMEOUT = 1.0       # Claude builds its accessibility tree lazily: the first look may find nothing
SEARCH_RETRY = 0.15

# UI Automation ids
UIA_EDIT_CONTROL_TYPE = 50004
UIA_CONTROL_TYPE_PROPERTY = 30003
TREE_SCOPE_DESCENDANTS = 4


def choose_prompt(candidates: list[dict]) -> int | None:
    """Pick the session's message box among Edit elements.

    Each candidate: {"cls": str, "rect": (left, top, width, height), "offscreen": bool, "focused": bool}.
    Prefer the one that already has focus; otherwise the widest (the main session column in split view).
    """
    usable = [i for i, c in enumerate(candidates)
              if PROMPT_CLASS in (c.get("cls") or "") and not c.get("offscreen")
              and c["rect"][2] > 0 and c["rect"][3] > 0]
    if not usable:
        return None
    for i in usable:
        if candidates[i].get("focused"):
            return i
    return max(usable, key=lambda i: candidates[i]["rect"][2])


def focus_claude_prompt(hwnd: int) -> str:
    """Returns "already", "focused", "not_found", "failed" or "unavailable". Never raises."""
    try:
        import comtypes
        import comtypes.client
    except Exception:
        log.warning("prompt focus: comtypes not installed, pasting where Claude's focus is")
        return "unavailable"
    try:
        comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
        initialized = True
    except OSError:
        initialized = False      # COM already initialised differently on this thread: just use it
    try:
        return _focus(hwnd, comtypes.client)
    except Exception:
        log.exception("prompt focus failed")
        return "failed"
    finally:
        if initialized:
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass


def _focus(hwnd: int, client) -> str:
    client.GetModule("UIAutomationCore.dll")
    from comtypes.gen import UIAutomationClient as uia_mod

    uia = client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
    try:
        root = uia.ElementFromHandle(hwnd)
        cond = uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_EDIT_CONTROL_TYPE)
        deadline = time.monotonic() + SEARCH_TIMEOUT
        while True:
            elements, candidates = _edits(root, cond)
            idx = choose_prompt(candidates)
            if idx is not None or time.monotonic() >= deadline:
                break
            time.sleep(SEARCH_RETRY)
        if idx is None:
            log.warning("prompt focus: message box not found among %d fields", len(candidates))
            return "not_found"
        el, info = elements[idx], candidates[idx]
        if info["focused"]:
            log.info("prompt focus: already in the message box %s", info["rect"])
            return "already"
        el.SetFocus()
        time.sleep(0.05)
        ok = bool(el.CurrentHasKeyboardFocus)
        log.info("prompt focus: message box %s focus %s", info["rect"], "ok" if ok else "not confirmed")
        return "focused" if ok else "failed"
    finally:
        del uia


def _edits(root, cond) -> tuple[list, list[dict]]:
    found = root.FindAll(TREE_SCOPE_DESCENDANTS, cond)
    elements, candidates = [], []
    for i in range(found.Length):
        el = found.GetElement(i)
        try:
            r = el.CurrentBoundingRectangle
            candidates.append({
                "cls": el.CurrentClassName or "",
                "rect": (r.left, r.top, r.right - r.left, r.bottom - r.top),
                "offscreen": bool(el.CurrentIsOffscreen),
                "focused": bool(el.CurrentHasKeyboardFocus),
            })
            elements.append(el)
        except Exception:
            continue
    return elements, candidates
