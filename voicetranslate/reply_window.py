"""Window with the translation of a Claude reply: above the input bar, never takes the focus from Claude.

Header: title, «Копировать», «Читать вслух» / «Стоп», «✕». Body: the translation with its Markdown formatting
drawn (reply_render): headings, bold, italic, code, lists, quotes, links (open in the browser), tables, rules.
"""

from __future__ import annotations

import logging
import time
from typing import Callable

from .reply_render import render
from .reply_translate import speakable

log = logging.getLogger(__name__)

BG = "#262626"
HEAD_BG = "#1f1f1f"
FG = "#ececec"
MUTED = "#9a9a9a"
ERR = "#ff7b72"
CODE_BG = "#333333"
BTN_BG = "#3a3a3a"
BTN_HOVER = "#4a4a4a"
LINK = "#8ab4f8"
RULE = "#4a4a4a"
QUOTE_BAR = "#5a5a5a"
WIDTH = 640
MAX_HEIGHT_SHARE = 0.55        # of the work area height
SPEAK_START_GRACE = 2.0        # seconds: Windows starts the voice a moment after Speak()


class ReplyWindow:
    def __init__(self, root, *, speak: Callable[[str], None], stop_speaking: Callable[[], None],
                 is_speaking: Callable[[], bool], anchor: Callable[[], tuple[int, int, int] | None],
                 work_area: Callable[[], tuple[int, int, int, int]], scale: float = 1.0):
        import tkinter as tk
        import tkinter.font as tkfont
        self.root = root
        self._speak, self._stop, self._is_speaking = speak, stop_speaking, is_speaking
        self.anchor, self.work_area = anchor, work_area
        self.k = k = max(1.0, scale)
        self.markdown = ""
        self.visible = False
        self._poll_job = None
        self._speak_started = 0.0     # monotonic time of the last Speak(), 0 = not speaking
        self._dragged = False

        w = self.win = tk.Toplevel(root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=HEAD_BG, highlightthickness=1, highlightbackground="#4a4a4a")
        body_font = tkfont.Font(family="Segoe UI", size=11)
        head_font = tkfont.Font(family="Segoe UI", size=10, weight="bold")
        mono = tkfont.Font(family="Consolas", size=10)
        self._fonts = {}          # (size, bold, italic, mono) -> Font, for combined formatting
        self._links = 0
        self._tables = []         # embedded widgets of the current text (destroyed on new content)

        # the window has no Windows frame: thin edges to drag for resizing (top corners resize both ways)
        self._size: tuple[int, int] | None = None     # set by the user; kept while the program runs
        self._resize_from = None
        edge = max(4, round(5 * k))
        top = self._edge(w, "n", height=edge)
        top.pack(side="top", fill="x")
        top.bind("<Motion>", lambda e: top.config(cursor=_cursor(self._top_edges(e.x))))
        top.bind("<ButtonPress-1>", lambda e: self._resize_start(e, self._top_edges(e.x)))
        self._edge(w, "s", height=edge).pack(side="bottom", fill="x")
        head = tk.Frame(w, bg=HEAD_BG)
        head.pack(fill="x")
        self.title = tk.Label(head, text="Перевод ответа Claude", bg=HEAD_BG, fg=FG, font=head_font, anchor="w")
        self.title.pack(side="left", padx=(round(12 * k), 0), pady=round(6 * k))
        self.close_btn = self._button(head, "✕", self.hide)
        self.close_btn.pack(side="right", padx=(0, round(6 * k)))
        self.speak_btn = self._button(head, "🔊 Читать вслух", self._toggle_speak)
        self.speak_btn.pack(side="right", padx=round(4 * k))
        self.copy_btn = self._button(head, "Копировать", self._copy)
        self.copy_btn.pack(side="right", padx=round(4 * k))
        for wid in (head, self.title):
            wid.bind("<ButtonPress-1>", self._drag_start)
            wid.bind("<B1-Motion>", self._drag)

        self.footer = tk.Label(w, text="", bg=HEAD_BG, fg=MUTED, font=("Segoe UI", 9), anchor="w",
                               justify="left")
        self.footer.pack(side="bottom", fill="x", padx=round(12 * k), pady=(round(2 * k), round(4 * k)))
        self._edge(w, "w", width=edge).pack(side="left", fill="y")
        self._edge(w, "e", width=edge).pack(side="right", fill="y")
        body = tk.Frame(w, bg=BG)
        body.pack(fill="both", expand=True)
        self.text = tk.Text(body, wrap="word", bg=BG, fg=FG, font=body_font, bd=0, highlightthickness=0,
                            padx=round(12 * k), pady=round(8 * k), insertbackground=BG, cursor="arrow",
                            spacing1=round(2 * k), spacing3=round(2 * k))
        sb = tk.Scrollbar(body, command=self.text.yview)
        self.text.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        self.text.pack(side="left", fill="both", expand=True)
        t = self.text
        t.tag_configure("code", background=CODE_BG)
        t.tag_configure("codeblock", font=mono, background=CODE_BG, lmargin1=round(8 * k), lmargin2=round(8 * k))
        for n, size in ((1, 15), (2, 13), (3, 12)):
            t.tag_configure(f"h{n}", spacing1=round(8 * k), spacing3=round(3 * k))
        t.tag_configure("quote", foreground="#c8c8c8", lmargin1=round(14 * k), lmargin2=round(14 * k))
        t.tag_configure("s", overstrike=True)
        t.tag_configure("link", foreground=LINK, underline=True)
        t.tag_bind("link", "<Enter>", lambda e: t.config(cursor="hand2"))
        t.tag_bind("link", "<Leave>", lambda e: t.config(cursor="arrow"))
        for lvl in range(4):
            left = round((6 + 18 * lvl) * k)
            hang = left + round(16 * k)
            t.tag_configure(f"li{lvl}", lmargin1=left, lmargin2=hang, tabs=(hang,))
        self.text.tag_configure("muted", foreground=MUTED)
        self.text.tag_configure("error", foreground=ERR)
        self.text.bind("<Key>", lambda e: "break" if e.keysym not in ("Up", "Down", "Prior", "Next") else None)
        # The window never takes the keyboard focus (Claude keeps it), so Ctrl+C cannot reach it:
        # the selection is copied by the header button or the right-click menu.
        self.text.bind("<<Selection>>", lambda e: self._update_copy_label())
        self.text.bind("<Button-3>", self._context_menu)
        self.menu = tk.Menu(w, tearoff=0)
        self.menu.add_command(label="Копировать выделенное", command=self._copy_selection)
        self.menu.add_command(label="Копировать всё", command=self._copy_all)
        self.menu.add_separator()
        self.menu.add_command(label="Выделить всё", command=self._select_all)
        for wid in (head, self.title, self.footer, sb, self.text):
            self._wheel_scrolls_text(wid)

        self.grip = tk.Label(w, text="◢", bg=HEAD_BG, fg=MUTED, font=("Segoe UI", 8), cursor=_cursor("se"))
        self.grip.place(relx=1.0, rely=1.0, anchor="se")
        self._bind_resize(self.grip, "se")

        self._drag_offset = (0, 0)

    # --- resizing ---
    def _edge(self, parent, edges: str, **size):
        import tkinter as tk
        f = tk.Frame(parent, bg=HEAD_BG, cursor=_cursor(edges), **size)
        if edges != "n":                   # the top edge picks its corners by the mouse position
            self._bind_resize(f, edges)
        else:
            f.bind("<B1-Motion>", self._resize)
            f.bind("<ButtonRelease-1>", self._resize_end)
        return f

    def _bind_resize(self, widget, edges: str) -> None:
        widget.bind("<ButtonPress-1>", lambda e: self._resize_start(e, edges))
        widget.bind("<B1-Motion>", self._resize)
        widget.bind("<ButtonRelease-1>", self._resize_end)

    def _top_edges(self, x: int) -> str:
        corner = round(16 * self.k)
        if x < corner:
            return "nw"
        if x > self.win.winfo_width() - corner:
            return "ne"
        return "n"

    def _resize_start(self, e, edges: str) -> None:
        g = self.win
        self._resize_from = (edges, e.x_root, e.y_root, (g.winfo_x(), g.winfo_y(), g.winfo_width(), g.winfo_height()))

    def _resize(self, e) -> None:
        if not self._resize_from:
            return
        edges, x0, y0, start = self._resize_from
        k = self.k
        left, top, right, bottom = self.work_area()
        x, y, w, h = resize_geometry(edges, start, e.x_root - x0, e.y_root - y0,
                                     round(MIN_W * k), round(MIN_H * k), (left, top, right, bottom))
        self.win.geometry(f"{w}x{h}+{x}+{y}")
        self._size = (w, h)
        self._dragged = True

    def _resize_end(self, e) -> None:
        if not self._resize_from:
            return
        self._resize_from = None
        if self.markdown:                  # tables and rules are drawn for the width: redraw for the new one
            self.win.update_idletasks()
            first = self.text.yview()[0]
            self._set_body(render(self.markdown))
            self.text.yview_moveto(first)          # the reader stays where they were

    def _button(self, parent, text, cmd):
        import tkinter as tk
        b = tk.Label(parent, text=text, bg=BTN_BG, fg=FG, font=("Segoe UI", 9), padx=round(10 * self.k),
                     pady=round(3 * self.k), cursor="hand2")
        b.bind("<ButtonRelease-1>", lambda e: cmd())
        b.bind("<Enter>", lambda e: b.config(bg=BTN_HOVER))
        b.bind("<Leave>", lambda e: b.config(bg=BTN_BG))
        return b

    def _on_wheel(self, e) -> str:
        """By pixels: a table is one tall "line" of the text, scrolling by lines would jump over it."""
        line_h = self.text.tk.call("font", "metrics", self.text.cget("font"), "-linespace")
        self.text.yview_scroll(wheel_units(e.delta) * int(line_h), "pixels")
        return "break"

    def _wheel_scrolls_text(self, widget) -> None:
        """Tables and rules are separate widgets inside the text: the wheel over them would not scroll it."""
        widget.bind("<MouseWheel>", self._on_wheel)
        for child in widget.winfo_children():
            self._wheel_scrolls_text(child)

    # --- content ---
    def _font_tag(self, tags: tuple[str, ...]) -> str | None:
        """One Tk tag with the font that combines bold / italic / heading size / code."""
        import tkinter.font as tkfont
        size = 15 if "h1" in tags else 13 if "h2" in tags else 12 if "h3" in tags else None
        bold = "b" in tags or size is not None
        italic = "i" in tags
        mono = "code" in tags
        if not (bold or italic or mono or size):
            return None
        key = (size or (10 if mono else 11), bold, italic, mono)
        name = "f_%d_%d_%d_%d" % key
        if key not in self._fonts:
            self._fonts[key] = tkfont.Font(family="Consolas" if mono else "Segoe UI", size=key[0],
                                           weight="bold" if bold else "normal", slant="italic" if italic else "roman")
            self.text.tag_configure(name, font=self._fonts[key])
        return name

    def _link_tag(self, url: str) -> str:
        import webbrowser
        self._links += 1
        name = f"url{self._links}"
        self.text.tag_bind(name, "<ButtonRelease-1>", lambda e, u=url: webbrowser.open(u))
        return name

    def _inner_width(self) -> int:
        k = self.k
        w = self.text.winfo_width()
        if w < 100:
            w = round(WIDTH * k) - round(20 * k)
        return w - 2 * round(12 * k) - round(6 * k)

    def _table(self, rows: list[list[str]]):
        import tkinter as tk
        k = self.k
        frame = tk.Frame(self.text, bg=RULE, bd=0)
        cols = max(len(r) for r in rows)
        wrap = max(60, (self._inner_width() - cols * 2) // cols)
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                tk.Label(frame, text=cell, bg=HEAD_BG if r == 0 else BG, fg=FG, anchor="nw", justify="left",
                         font=("Segoe UI", 10, "bold" if r == 0 else "normal"), wraplength=wrap,
                         padx=round(6 * k), pady=round(3 * k)).grid(row=r, column=c, sticky="nsew", padx=(0, 1),
                                                                   pady=(0, 1))
        for c in range(cols):
            frame.grid_columnconfigure(c, weight=1, uniform="col")
        self._wheel_scrolls_text(frame)
        return frame

    def _set_body(self, items: list[tuple]) -> None:
        import tkinter as tk
        t = self.text
        t.configure(state="normal")
        for w in self._tables:
            w.destroy()
        self._tables = []
        t.delete("1.0", "end")
        for item in items:
            if item[0] == "text":
                _kind, text, tags, url = item
                names = [x for x in tags if x not in ("b", "i", "code")]
                if "code" in tags:
                    names.append("code")
                font = self._font_tag(tags)
                if font:
                    names.append(font)
                if url:
                    names.append(self._link_tag(url))
                t.insert("end", text, tuple(names))
            elif item[0] == "table":
                frame = self._table(item[1])
                self._tables.append(frame)
                if t.get("end-2c", "end-1c") not in ("\n", ""):
                    t.insert("end", "\n")
                t.window_create("end", window=frame, padx=0, pady=round(4 * self.k))
                t.insert("end", "\n")
            elif item[0] == "hr":
                rule = tk.Frame(t, bg=RULE, height=max(1, round(self.k)), width=self._inner_width())
                self._wheel_scrolls_text(rule)
                self._tables.append(rule)
                if t.get("end-2c", "end-1c") not in ("\n", ""):
                    t.insert("end", "\n")
                t.window_create("end", window=rule, pady=round(6 * self.k))
                t.insert("end", "\n")
        t.delete("end-2c", "end-1c") if t.get("end-2c", "end-1c") == "\n" else None
        t.yview_moveto(0)

    def show_message(self, text: str, kind: str = "muted") -> None:
        self.markdown = ""
        self._set_body([("text", text, ("error" if kind == "error" else "muted",), None)])
        self.footer.config(text="")
        self._update_speak_label()
        self.show()

    def show_translation(self, markdown: str, footer: str = "") -> None:
        if self._speaking():
            self._stop()
            self._speak_started = 0.0
        self.markdown = markdown
        self._set_body(render(markdown))
        self.footer.config(text=footer)
        self._update_speak_label()
        self.show()

    # --- buttons ---
    def _selected(self) -> str:
        try:
            return self.text.get("sel.first", "sel.last")
        except Exception:          # no selection
            return ""

    def _copy_label(self) -> str:
        return "Копировать выделенное" if self._selected().strip() else "Копировать"

    def _update_copy_label(self) -> None:
        if self.copy_btn.cget("text") != "Скопировано":
            self.copy_btn.config(text=self._copy_label())

    def _copy(self) -> None:
        """The header button: the selected text if there is one, otherwise the whole translation."""
        if self._selected().strip():
            self._copy_selection()
        else:
            self._copy_all()

    def _copy_selection(self) -> None:
        self._put_in_clipboard(self._selected())

    def _copy_all(self) -> None:
        self._put_in_clipboard(self.markdown)

    def _put_in_clipboard(self, text: str) -> None:
        if not text.strip():
            return
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.copy_btn.config(text="Скопировано")
            self.root.after(1500, lambda: self.copy_btn.config(text=self._copy_label()))
        except Exception:
            log.exception("copy failed")

    def _select_all(self) -> None:
        self.text.tag_add("sel", "1.0", "end-1c")
        self._update_copy_label()

    def _context_menu(self, e):
        has_sel = bool(self._selected().strip())
        self.menu.entryconfigure(0, state="normal" if has_sel else "disabled")
        self.menu.entryconfigure(1, state="normal" if self.markdown else "disabled")
        try:
            self.menu.tk_popup(e.x_root, e.y_root)
        finally:
            self.menu.grab_release()
        return "break"

    def speak_now(self) -> None:
        if not self.markdown:
            return
        self._speak_started = time.monotonic()
        self._speak(speakable(self.markdown))
        self._poll_speaking()

    def _speaking(self) -> bool:
        if not self._speak_started:
            return False
        if self._is_speaking():
            return True
        return time.monotonic() - self._speak_started < SPEAK_START_GRACE

    def toggle_speak(self) -> None:
        self._toggle_speak()

    def _toggle_speak(self) -> None:
        if self._speaking():
            self._stop()
            self._speak_started = 0.0
            self._update_speak_label()
        else:
            self.speak_now()

    def _update_speak_label(self) -> None:
        self.speak_btn.config(text="■ Остановить" if self._speaking() else "🔊 Читать вслух")

    def _poll_speaking(self) -> None:
        if self._poll_job is not None:
            self.root.after_cancel(self._poll_job)
            self._poll_job = None
        if not self._speaking():
            self._speak_started = 0.0
        self._update_speak_label()
        if self._speak_started:
            self._poll_job = self.root.after(300, self._poll_speaking)

    # --- placement / visibility ---
    def _place(self) -> None:
        k = self.k
        left, top, right, bottom = self.work_area()
        width = round(WIDTH * k)
        self.win.update_idletasks()
        line_h = self.text.tk.call("font", "metrics", self.text.cget("font"), "-linespace")
        try:
            body = int(self.text.count("1.0", "end", "ypixels")[0] or 0) if self.markdown else 0
        except Exception:
            body = 0
        if not body:
            lines = int(self.text.count("1.0", "end", "displaylines")[0] or 1) if self.markdown else 3
            body = lines * (line_h + round(4 * k))
        want = round(70 * k) + body + line_h + round(16 * k)
        height = max(round(140 * k), min(want, round((bottom - top) * MAX_HEIGHT_SHARE)))
        if self._size:                     # the size the user dragged the window to
            width = min(self._size[0], right - left)
            height = min(self._size[1], bottom - top)
        a = self.anchor()
        if a is not None:
            ax, ay, aw = a
            x = ax + (aw - width) // 2
            y = ay - height - round(8 * k)
        else:
            x, y = right - width - round(16 * k), bottom - height - round(16 * k)
        x = max(left, min(x, right - width))
        y = max(top, min(y, bottom - height))
        self.win.geometry(f"{width}x{height}+{x}+{y}")

    def show(self) -> None:
        first = not self.visible
        self.win.deiconify()
        if first or not self._dragged:
            self._place()
        if first:
            _make_no_activate(self.win)
        self.win.attributes("-topmost", True)
        self.win.lift()
        self.visible = True

    def hide(self) -> None:
        self._stop()
        self._speak_started = 0.0
        self._dragged = False
        self.visible = False
        self.win.withdraw()

    def destroy(self) -> None:
        try:
            self._stop()
            self.win.destroy()
        except Exception:
            pass

    def _drag_start(self, e) -> None:
        self._drag_offset = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y())

    def _drag(self, e) -> None:
        self._dragged = True
        self.win.geometry(f"+{e.x_root - self._drag_offset[0]}+{e.y_root - self._drag_offset[1]}")


MIN_W, MIN_H = 360, 160          # smallest window the user can drag it to (before screen scaling)

_CURSORS = {"n": "sb_v_double_arrow", "s": "sb_v_double_arrow", "w": "sb_h_double_arrow",
            "e": "sb_h_double_arrow", "nw": "size_nw_se", "se": "size_nw_se", "ne": "size_ne_sw",
            "sw": "size_ne_sw"}


def _cursor(edges: str) -> str:
    return _CURSORS.get(edges, "arrow")


def resize_geometry(edges: str, start: tuple[int, int, int, int], dx: int, dy: int, min_w: int, min_h: int,
                    area: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """New (x, y, width, height) when the `edges` ("n", "se", …) of a window at `start` are dragged by dx, dy.
    The opposite edges stay put; the window keeps a minimum size and stays inside the work area."""
    x, y, w, h = start
    left, top, right, bottom = area
    if "e" in edges:
        w = max(min_w, min(w + dx, right - x))
    if "w" in edges:
        nx = max(left, min(x + dx, x + w - min_w))
        w, x = w + (x - nx), nx
    if "s" in edges:
        h = max(min_h, min(h + dy, bottom - y))
    if "n" in edges:
        ny = max(top, min(y + dy, y + h - min_h))
        h, y = h + (y - ny), ny
    return x, y, w, h


def wheel_units(delta: int) -> int:
    """Lines to scroll for a mouse wheel turn (Windows: 120 per notch, down is negative): 3 per notch,
    at least one for the small steps of touchpads."""
    if not delta:
        return 0
    lines = round(-delta / 120 * 3)
    return lines or (-1 if delta > 0 else 1)


def _make_no_activate(win) -> None:
    """Clicks on the window never take the focus away from Claude's input box."""
    try:
        import ctypes
        win.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(win.winfo_id()) or win.winfo_id()
        GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE = -20, 0x80, 0x08000000
        u = ctypes.windll.user32
        u.SetWindowLongW(hwnd, GWL_EXSTYLE, u.GetWindowLongW(hwnd, GWL_EXSTYLE) | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE)
    except Exception:
        log.exception("no-activate style not set")
