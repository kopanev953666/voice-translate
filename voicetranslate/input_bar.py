"""Floating input bar on top of all windows, styled like Claude's own message box.

- type or paste text (Ctrl+V in any keyboard layout, or the right-click menu), or press the microphone and speak;
  press the pulsing microphone again to stop: the recognised text lands in the field, for checking;
- Enter translates the field and pastes it into Claude Desktop (Enter while recording: stop + send at once);
  Shift+Enter is a new line; the send button (arrow, far right) does exactly what Enter does;
- drag the bar by the dotted handle on the left (or its empty edges); the place is remembered;
- hovering a button shows what it does; the pictures are smooth images from `bar_art` (Tk's own canvas shapes
  have jagged edges).

The bar takes keyboard focus (it has a text field), so for "paste into the active window" it remembers the last
foreground window that is not ours and pastes there.
"""

from __future__ import annotations

import logging
import os
from typing import Callable

log = logging.getLogger(__name__)

# logical px (multiplied by the DPI scale k)
WIDTH = 600
HEIGHT = 64               # one line of text
LINE_EXTRA = 24           # height added per extra visible line
MAX_LINES = 5
CORNER = 18
MIC_R = 20                # microphone button radius
SEND_H = 34               # «Enter» key button height (same action as pressing Enter)
REPLY_H = 34              # "translate Claude's last reply" pill, left of the microphone (height)
BTN_GAP = 8
PAD = 14
GRIP_W = 30
CLICK_THRESHOLD = 4       # px of total movement below which a press+release is a click, not a drag
EDGE_MARGIN = 24          # px from the bottom of the work area for the default position
FRAME_MS = 40
TOPMOST_MS = 2000
FOREGROUND_POLL_MS = 300

KEY = "#010203"           # transparent key colour (corners outside the rounded rectangle); = bar_art.KEY
BAR_BG = "#2b2b2b"        # = bar_art.BAR_BG
TEXT_FG = "#ececec"
HINT_FG = "#8e8e8e"
TIP_DELAY_MS = 450

PLACEHOLDER = "Напишите или скажите по-русски…"

TIPS = {
    "send": "Перевести и вставить в Claude (Enter)",
    "mic": "Сказать голосом",
    "mic_recording": "Остановить запись",
    "mic_busy": "Распознаю речь…",
    "reply": "Перевести последний ответ Claude",
    "grip": "Перетащить строку",
}


# ---------------------------------------------------------------- pure helpers (tested)

def is_click(press: tuple[int, int], release: tuple[int, int], threshold: int = CLICK_THRESHOLD) -> bool:
    """A press and release closer than `threshold` px (in both axes) is a click; anything else was a drag."""
    return abs(release[0] - press[0]) < threshold and abs(release[1] - press[1]) < threshold


def clamp_position(x: int, y: int, w: int, h: int, area: tuple[int, int, int, int]) -> tuple[int, int]:
    """Keep the whole window inside the work area (left, top, right, bottom)."""
    left, top, right, bottom = area
    x = max(left, min(x, right - w))
    y = max(top, min(y, bottom - h))
    return x, y


def default_position(w: int, h: int, area: tuple[int, int, int, int]) -> tuple[int, int]:
    """Bottom centre, just above the taskbar."""
    left, top, right, bottom = area
    return left + (right - left - w) // 2, bottom - h - EDGE_MARGIN


def initial_position(saved_x: int, saved_y: int, w: int, h: int,
                     area: tuple[int, int, int, int]) -> tuple[int, int]:
    """Saved position (clamped, in case the screen changed) or the default one when nothing is saved."""
    if saved_x < 0 or saved_y < 0:
        return default_position(w, h, area)
    return clamp_position(saved_x, saved_y, w, h, area)


def hit_button(buttons: dict[str, tuple], x: float, y: float, slack: float = 0) -> str | None:
    """Name of the button under the point, or None. A button is a circle (cx, cy, r) or a pill
    (cx, cy, r, half_width): a horizontal capsule with round ends of radius r."""
    for name, b in buttons.items():
        cx, cy, r = b[:3]
        straight = max(0.0, b[3] - r) if len(b) > 3 else 0.0
        dx = max(0.0, abs(x - cx) - straight)
        if dx ** 2 + (y - cy) ** 2 <= (r + slack) ** 2:
            return name
    return None


# Windows virtual-key codes: they do not depend on the keyboard layout, unlike Tk's keysyms
CTRL_KEYS = {86: "<<Paste>>", 67: "<<Copy>>", 88: "<<Cut>>", 90: "<<Undo>>", 89: "<<Redo>>", 65: "select_all"}


def visible_lines(display_lines: int) -> int:
    """How many lines the field shows: grows with the text, 1..MAX_LINES."""
    return max(1, min(MAX_LINES, display_lines))


# ---------------------------------------------------------------- Tk widget

class InputBar:
    def __init__(self, root, *, on_mic: Callable[[], None],
                 on_submit: Callable[[str], None], on_moved: Callable[[int, int], None],
                 position: tuple[int, int], work_area: Callable[[], tuple[int, int, int, int]],
                 scale: float = 1.0, on_reply: Callable[[], None] | None = None, reply_label: str = "RU",
                 reply_tip: str = TIPS["reply"],
                 reply_counts: dict[int, str] | None = None,
                 get_reply_count: Callable[[], int] | None = None,
                 on_reply_count: Callable[[int], None] | None = None):
        import tkinter as tk
        import tkinter.font as tkfont
        self.root = root
        self.on_mic, self.on_submit, self.on_moved = on_mic, on_submit, on_moved
        self.on_reply, self.reply_label, self.reply_tip = on_reply, reply_label, reply_tip
        # right-click on the reply button: how many last replies it translates
        self.reply_counts = reply_counts or {}
        self.get_reply_count, self.on_reply_count = get_reply_count, on_reply_count
        self._buttons: dict[str, tuple] = {}   # name -> (cx, cy, r[, half_width]), set by _draw
        self._btn_down: str | None = None
        self._hover_btn: str | None = None
        self._photos: dict = {}                # cached Tk images of the bar and its buttons
        self._send_enabled = False
        self._tip = _Tip(root)
        self._tip_job = None
        self.work_area = work_area
        self.k = k = max(1.0, scale)
        self.w = round(WIDTH * k)
        self.lines = 1
        self.h = self._height_for(1)
        self.state = "idle"
        self._frame = 0
        self._anim_job = self._top_job = self._fg_job = None
        self._press_root: tuple[int, int] | None = None
        self._press_offset = (0, 0)
        self._dragging = False
        self._enter_down = False
        self._placeholder = False
        self.last_foreground = 0        # last window outside this process that had focus
        self.visible = False

        w = self.win = tk.Toplevel(root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=KEY)
        try:
            w.attributes("-transparentcolor", KEY)
        except Exception:
            pass
        c = self.canvas = tk.Canvas(w, width=self.w, height=self.h, bg=KEY, highlightthickness=0, bd=0)
        c.pack(fill="both", expand=True)

        self.font = tkfont.Font(family="Segoe UI", size=12)
        self.text = tk.Text(c, height=1, wrap="word", bd=0, highlightthickness=0, relief="flat",
                            bg=BAR_BG, fg=TEXT_FG, insertbackground=TEXT_FG, font=self.font,
                            padx=0, pady=0, undo=True)
        self.text.tag_configure("hint", foreground=HINT_FG)
        self._text_item = c.create_window(0, 0, anchor="nw", window=self.text)

        c.bind("<ButtonPress-1>", self._press)
        c.bind("<B1-Motion>", self._motion)
        c.bind("<ButtonRelease-1>", self._release)
        # Buttons are hit-tested by position: the animation redraws the items every frame, so item bindings
        # would lose a click whose press and release land on different (re-created) items.
        c.bind("<Motion>", self._hover)
        c.bind("<Leave>", lambda e: self._set_hover(None))
        c.bind("<Button-3>", self._canvas_right_click)

        t = self.text
        t.bind("<ButtonPress-1>", self._focus_field, add="+")
        t.bind("<FocusIn>", lambda e: self._hide_placeholder())
        t.bind("<FocusOut>", lambda e: self._show_placeholder_if_empty())
        t.bind("<KeyPress-Return>", self._enter_press)
        t.bind("<KeyRelease-Return>", self._enter_release)
        t.bind("<Shift-KeyPress-Return>", lambda e: None)      # default: new line
        t.bind("<KeyRelease>", lambda e: self._autosize(), add="+")
        t.bind("<Enter>", lambda e: self._set_hover(None), add="+")
        t.bind("<<Paste>>", lambda e: self.root.after(1, self._autosize), add="+")
        # Tk binds Ctrl+V/C/X/A/Z to Latin letters only: with the Russian layout they do nothing.
        t.bind("<Control-KeyPress>", self._ctrl_key)
        t.bind("<Button-3>", self._context_menu)
        self.menu = tk.Menu(self.win, tearoff=0)
        for label, action in (("Вырезать", "<<Cut>>"), ("Копировать", "<<Copy>>"), ("Вставить", "<<Paste>>")):
            self.menu.add_command(label=label, command=lambda a=action: self._edit(a))
        self.menu.add_separator()
        self.menu.add_command(label="Выделить всё", command=self._select_all)

        x, y = position
        w.geometry(f"{self.w}x{self.h}+{x}+{y}")
        self._show_placeholder_if_empty()
        self._draw()

    # --- geometry ---
    def _height_for(self, lines: int) -> int:
        return round((HEIGHT + (lines - 1) * LINE_EXTRA) * self.k)

    def _autosize(self) -> None:
        enabled = bool(self.get_text())
        if enabled != self._send_enabled:
            self._send_enabled = enabled
            self._draw()
        if self._placeholder:
            n = 1
        else:
            try:
                n = int(self.text.count("1.0", "end-1c", "displaylines")[0]) + 1
            except Exception:
                n = 1
        n = visible_lines(n)
        if n == self.lines:
            return
        self.lines = n
        self.h = self._height_for(n)
        x, y = self.win.winfo_x(), self.win.winfo_y()
        bottom = y + self.win.winfo_height()
        y = bottom - self.h                     # grow upwards, keep the bottom edge in place
        x, y = clamp_position(x, y, self.w, self.h, self.work_area())
        self.canvas.config(height=self.h)
        self.win.geometry(f"{self.w}x{self.h}+{x}+{y}")
        self._draw()

    # --- field ---
    def _focus_field(self, _e=None):
        try:
            self.win.focus_force()
            self.text.focus_set()
        except Exception:
            pass

    def _show_placeholder_if_empty(self) -> None:
        if self._placeholder or self.text.get("1.0", "end-1c").strip():
            return
        if self.root.focus_get() is self.text:
            return
        self.text.delete("1.0", "end")
        self.text.insert("1.0", PLACEHOLDER, ("hint",))
        self._placeholder = True

    def _hide_placeholder(self) -> None:
        if self._placeholder:
            self.text.delete("1.0", "end")
            self._placeholder = False

    # --- clipboard / editing ---
    def _edit(self, action: str) -> None:
        self._hide_placeholder()
        try:
            self.text.event_generate(action)
        except Exception:
            pass                     # e.g. a picture in the clipboard
        self.root.after(1, self._autosize)

    def _select_all(self) -> None:
        if self._placeholder:
            return
        self.text.tag_add("sel", "1.0", "end-1c")
        self.text.mark_set("insert", "end-1c")

    def _ctrl_key(self, e):
        action = CTRL_KEYS.get(e.keycode)
        if action is None:
            return None
        if action == "select_all":
            self._select_all()
        else:
            self._edit(action)
        return "break"

    def _context_menu(self, e):
        self._focus_field()
        try:
            # above the bar: the bar is topmost and would cover a menu opened over it
            self.menu.update_idletasks()
            y = self.win.winfo_y() - self.menu.winfo_reqheight()
            if y < self.work_area()[1]:
                y = self.win.winfo_y() + self.win.winfo_height()
            self.menu.tk_popup(e.x_root, y)
        finally:
            self.menu.grab_release()
        return "break"

    def _popup_above(self, menu, x_root: int) -> None:
        """Menus open above the bar: the bar is topmost and would cover a menu opened over it."""
        try:
            menu.update_idletasks()
            y = self.win.winfo_y() - menu.winfo_reqheight()
            if y < self.work_area()[1]:
                y = self.win.winfo_y() + self.win.winfo_height()
            menu.tk_popup(x_root, y)
        finally:
            menu.grab_release()

    def _canvas_right_click(self, e):
        if self._hit(e.x, e.y) != "reply" or not self.reply_counts or self.on_reply_count is None:
            return None
        import tkinter as tk
        self._tip.hide()
        current = self.get_reply_count() if self.get_reply_count else 0
        menu = tk.Menu(self.win, tearoff=0)
        menu.add_command(label="Сколько ответов переводить:", state="disabled")
        self._count_var = tk.IntVar(master=self.win, value=current)
        for n, label in self.reply_counts.items():
            menu.add_radiobutton(label=label, value=n, variable=self._count_var,
                                 command=lambda n=n: self._set_reply_count(n))
        self._popup_above(menu, e.x_root)
        return "break"

    def _set_reply_count(self, n: int) -> None:
        try:
            self.on_reply_count(n)
        except Exception:
            log.exception("reply count not saved")

    def get_text(self) -> str:
        return "" if self._placeholder else self.text.get("1.0", "end-1c").strip()

    def clear(self) -> None:
        self._hide_placeholder()
        self.text.delete("1.0", "end")
        self._autosize()
        self._show_placeholder_if_empty()

    def append_text(self, text: str) -> None:
        """Dictated text goes after what is already typed; the field gets focus so Enter sends it."""
        self._hide_placeholder()
        current = self.text.get("1.0", "end-1c")
        sep = "" if not current.strip() or current.endswith((" ", "\n")) else " "
        self.text.insert("end", sep + text.strip())
        self.text.see("end")
        self._autosize()
        self._focus_field()
        self.text.mark_set("insert", "end")

    # --- Enter: act on key release, so Enter is already up when Claude gets the focus ---
    def _enter_press(self, e):
        if e.state & 0x0001:            # Shift held: new line
            return None
        self._enter_down = True
        return "break"

    def _enter_release(self, e):
        if not self._enter_down:
            return None
        self._enter_down = False
        try:
            self.on_submit(self.get_text())
        except Exception:
            log.exception("submit failed")
        return "break"

    # --- visibility ---
    def show(self) -> None:
        w = self.win
        w.deiconify()
        w.update_idletasks()
        _restore_if_minimized(w)
        w.attributes("-topmost", True)
        w.lift()
        self.visible = True
        self._keep_on_top()
        self._install_foreground_hook()
        self._watch_foreground()

    def hide(self) -> None:
        self.visible = False
        self._set_hover(None)
        for name in ("_top_job", "_fg_job"):
            job = getattr(self, name)
            if job is not None:
                self.root.after_cancel(job)
                setattr(self, name, None)
        self.win.withdraw()

    def destroy(self) -> None:
        for job in (self._anim_job, self._top_job, self._fg_job):
            if job is not None:
                try:
                    self.root.after_cancel(job)
                except Exception:
                    pass
        self._anim_job = self._top_job = self._fg_job = None
        self._remove_foreground_hook()
        self._tip.destroy()
        try:
            self.win.destroy()
        except Exception:
            pass

    def _keep_on_top(self) -> None:
        if not self.visible:
            return
        try:
            self.win.attributes("-topmost", True)
            self.win.lift()
        except Exception:
            return
        self._top_job = self.root.after(TOPMOST_MS, self._keep_on_top)

    def _install_foreground_hook(self) -> None:
        """Windows tells us at once when the active window changes, so a quick click from another window
        into the bar never loses which window was active before (polling below is only a fallback)."""
        if getattr(self, "_hook", None):
            return
        try:
            import ctypes
            from ctypes import wintypes
            WINEVENTPROC = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND,
                                              wintypes.LONG, wintypes.LONG, wintypes.DWORD, wintypes.DWORD)

            def on_foreground(_hook, _event, hwnd, _obj, _child, _thread, _time):
                if hwnd and not _is_own_window(int(hwnd)):
                    self.last_foreground = int(hwnd)

            self._hook_proc = WINEVENTPROC(on_foreground)       # keep a reference: ctypes callback
            EVENT_SYSTEM_FOREGROUND, WINEVENT_OUTOFCONTEXT = 0x0003, 0x0000
            self._hook = ctypes.windll.user32.SetWinEventHook(
                EVENT_SYSTEM_FOREGROUND, EVENT_SYSTEM_FOREGROUND, 0, self._hook_proc, 0, 0, WINEVENT_OUTOFCONTEXT)
        except Exception:
            log.exception("foreground hook not installed")
            self._hook = None

    def _remove_foreground_hook(self) -> None:
        hook = getattr(self, "_hook", None)
        if hook:
            try:
                import ctypes
                ctypes.windll.user32.UnhookWinEvent(hook)
            except Exception:
                pass
        self._hook = None

    def _watch_foreground(self) -> None:
        if not self.visible:
            return
        hwnd = _foreground_outside_this_process()
        if hwnd:
            self.last_foreground = hwnd
        self._fg_job = self.root.after(FOREGROUND_POLL_MS, self._watch_foreground)

    # --- state / animation ---
    def set_state(self, state: str) -> None:
        if state == self.state:
            return
        self.state = state
        self._frame = 0
        if self._hover_btn == "mic":
            self._show_tip_now("mic")
        if state in ("recording", "busy"):
            if self._anim_job is None:
                self._tick()
        else:
            if self._anim_job is not None:
                self.root.after_cancel(self._anim_job)
                self._anim_job = None
            self._draw()

    def _tick(self) -> None:
        self._frame += 1
        self._draw()
        self._anim_job = self.root.after(FRAME_MS, self._tick)

    def set_reply_label(self, label: str, tip: str) -> None:
        """The language of the reply button changed in the settings."""
        if (label, tip) == (self.reply_label, self.reply_tip):
            return
        self.reply_label, self.reply_tip = label, tip
        self._photos = {k: v for k, v in self._photos.items() if k[0] != "reply"}
        self._draw()

    def _photo(self, key, make):
        ph = self._photos.get(key)
        if ph is None:
            from PIL import ImageTk
            ph = self._photos[key] = ImageTk.PhotoImage(make(), master=self.root)
        return ph

    def _draw(self) -> None:
        from . import bar_art as art
        c, k = self.canvas, self.k
        c.delete("shape")
        W, H = self.w, self.h
        bg = self._photo(("bg", W, H), lambda: art.bar_background(W, H, CORNER * k, k, PAD * k + 6 * k))
        c.create_image(0, 0, anchor="nw", image=bg, tags=("shape",))
        my = H - HEIGHT * k / 2
        hov = self._hover_btn
        # «Enter» key (far right), the microphone to its left, the reply pill to the left of the microphone
        send = self._photo(("send", self._send_enabled, hov == "send"),
                           lambda: art.enter_key(SEND_H * k, self._send_enabled, hov == "send"))
        sw = send.width()
        bx = W - PAD * k - sw / 2
        mx = bx - sw / 2 - BTN_GAP * k - MIC_R * k
        self._buttons = {"send": (bx, my, SEND_H * k / 2, sw / 2), "mic": (mx, my, MIC_R * k)}
        right_of_text = mx - MIC_R * k - 10 * k
        if self.on_reply is not None:
            img = self._photo(("reply", hov == "reply"),
                              lambda: art.reply_button(REPLY_H * k, self.reply_label, hov == "reply"))
            pw = img.width()
            rcx = mx - MIC_R * k - BTN_GAP * k - pw / 2
            c.create_image(round(rcx), round(my), image=img, tags=("shape",))
            self._buttons["reply"] = (rcx, my, REPLY_H * k / 2, pw / 2)
            right_of_text = rcx - pw / 2 - 10 * k
        c.create_image(round(bx), round(my), image=send, tags=("shape",))
        state = self.state
        frame = self._frame % art.ANIM_FRAMES if state in ("recording", "busy") else 0
        mic = self._photo(("mic", state, hov == "mic", frame),
                          lambda: art.mic_button(MIC_R * k, state, hov == "mic", frame, ring=7 * k))
        c.create_image(round(mx), round(my), image=mic, tags=("shape",))
        # text field between the handle and the buttons
        left = PAD * k + GRIP_W * k
        top = (HEIGHT * k - self.font.metrics("linespace")) / 2
        c.coords(self._text_item, left, max(4 * k, top))
        c.itemconfigure(self._text_item, width=max(50, right_of_text - left),
                        height=max(10, H - 2 * max(4 * k, top)))
        self.text.config(height=self.lines)
        c.tag_raise(self._text_item)

    # --- hover: highlight and a hint above the button ---
    def _tip_key(self, name: str) -> str:
        if name == "mic" and self.state in ("recording", "busy"):
            return f"mic_{self.state}"
        return name

    def _tip_text(self, name: str) -> str:
        if name == "reply":
            text = self.reply_tip
            if self.reply_counts and self.get_reply_count:
                label = self.reply_counts.get(self.get_reply_count(), "")
                if label:
                    text += f": {label.lower()}"
                text += "\nПравый щелчок — сколько ответов переводить"
            return text
        return TIPS.get(self._tip_key(name), "")

    def _set_hover(self, name: str | None) -> None:
        if name == self._hover_btn:
            return
        self._hover_btn = name
        if self._tip_job is not None:
            self.root.after_cancel(self._tip_job)
            self._tip_job = None
        self._tip.hide()
        if name is not None:
            self._tip_job = self.root.after(TIP_DELAY_MS, lambda: self._show_tip_now(name))
        if self._anim_job is None:
            self._draw()

    def _show_tip_now(self, name: str) -> None:
        self._tip_job = None
        if self._hover_btn != name or not self.visible:
            return
        if name == "grip":
            cx, top = self.win.winfo_x() + (PAD + GRIP_W / 2) * self.k, self.win.winfo_y()
        else:
            b = self._buttons.get(name)
            if b is None:
                return
            cx = self.win.winfo_x() + b[0]
            top = self.win.winfo_y() + b[1] - b[2]
        self._tip.show(self._tip_text(name), cx, top - 8 * self.k, self.work_area())

    # --- buttons ---
    def _mic_click(self, _e=None):
        try:
            self.on_mic()
        except Exception:
            log.exception("mic click failed")
        return "break"

    def _reply_click(self, _e=None):
        try:
            if self.on_reply is not None:
                self.on_reply()
        except Exception:
            log.exception("reply click failed")
        return "break"

    def _send_click(self, _e=None):
        """Same as pressing Enter in the field."""
        try:
            self.on_submit(self.get_text())
        except Exception:
            log.exception("send click failed")
        return "break"

    def _hit(self, x: float, y: float) -> str | None:
        return hit_button(self._buttons, x, y, slack=4 * self.k)

    def _hover(self, e) -> None:
        if self._press_root is not None:
            return
        name = self._hit(e.x, e.y)
        on_grip = not name and e.x < (PAD + GRIP_W) * self.k
        cursor = "hand2" if name else ("fleur" if on_grip else "")
        if self.canvas.cget("cursor") != cursor:
            self.canvas.config(cursor=cursor)
        self._set_hover(name or ("grip" if on_grip else None))

    # --- dragging (handle and empty edges; the field and the buttons have their own bindings) ---
    def _press(self, e) -> None:
        self._tip.hide()
        self._btn_down = self._hit(e.x, e.y)
        if self._btn_down:
            self._press_root = None
            return
        self._press_root = (e.x_root, e.y_root)
        self._press_offset = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y())
        self._dragging = False

    def _motion(self, e) -> None:
        if self._press_root is None:
            return
        if not self._dragging and is_click(self._press_root, (e.x_root, e.y_root)):
            return
        self._dragging = True
        x, y = clamp_position(e.x_root - self._press_offset[0], e.y_root - self._press_offset[1],
                              self.w, self.h, self.work_area())
        self.win.geometry(f"+{x}+{y}")

    def _release(self, e) -> None:
        btn, self._btn_down = self._btn_down, None
        if btn:
            if self._hit(e.x, e.y) == btn:
                {"mic": self._mic_click, "send": self._send_click, "reply": self._reply_click}[btn]()
            return
        press, self._press_root = self._press_root, None
        if press is None:
            return
        if self._dragging:
            self._dragging = False
            try:
                self.on_moved(self.win.winfo_x(), self.win.winfo_y())
            except Exception:
                log.exception("saving bar position failed")
        else:
            self._focus_field()          # a click on the empty edge just puts the cursor into the field


class _Tip:
    """Small hint above the bar. Never takes the focus."""

    def __init__(self, root):
        self.root = root
        self.win = None

    def _build(self):
        import tkinter as tk
        w = self.win = tk.Toplevel(self.root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg="#555555")
        self.label = tk.Label(w, text="", bg="#1c1c1c", fg="#ececec", font=("Segoe UI", 9), padx=8, pady=4,
                              justify="left")
        self.label.pack(padx=1, pady=1)
        _no_activate(w)

    def show(self, text: str, cx: float, bottom: float, area) -> None:
        if not text:
            return
        if self.win is None:
            self._build()
        self.label.config(text=text)
        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        x, y = clamp_position(round(cx - w / 2), round(bottom - h), w, h, area)
        self.win.geometry(f"+{x}+{y}")
        self.win.deiconify()
        self.win.attributes("-topmost", True)
        self.win.lift()

    def hide(self) -> None:
        if self.win is not None:
            self.win.withdraw()

    def destroy(self) -> None:
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None


def _no_activate(win) -> None:
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = -20, 0x80, 0x08000000
        u = ctypes.windll.user32
        u.SetWindowLongW(hwnd, GWL_EXSTYLE, u.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
    except Exception:
        pass


def _is_own_window(hwnd: int) -> bool:
    try:
        import ctypes
        from ctypes import wintypes
        pid = wintypes.DWORD()
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        return pid.value == os.getpid()
    except Exception:
        return True


def _foreground_outside_this_process() -> int:
    try:
        import ctypes
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return 0 if not hwnd or _is_own_window(int(hwnd)) else int(hwnd)
    except Exception:
        return 0


def _restore_if_minimized(win) -> None:
    """A launcher that starts the process minimized would leave the bar as an iconic stub."""
    try:
        import ctypes
        from .app import _hwnd_of
        hwnd = _hwnd_of(win)
        u = ctypes.windll.user32
        if hwnd and u.IsIconic(hwnd):
            u.ShowWindow(hwnd, 4)     # SW_SHOWNOACTIVATE
    except Exception:
        pass
