"""Desktop app: tray icon (pystray), tkinter windows (status, text input, settings), global hotkeys.

Threads:
- main thread: tkinter mainloop; everything that touches Tk runs here (via App.post -> queue -> root.after);
- pystray thread (run_detached) and keyboard hook thread: only call Controller / App.post;
- one background worker per job (recognize -> translate -> insert), guarded by Controller's busy state.
"""

from __future__ import annotations

import logging
import queue
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Callable

from . import autostart, pipeline
from .audio import Recorder
from .config import APP_DIR, LANGUAGES, MODELS_DIR, Settings, load_settings, save_settings
from .errors import InsertError, VTError
from .hotkeys import ACTIONS, MODIFIERS, hotkey_conflict, hotkey_map, hotkey_problem, normalize_hotkey, pretty_hotkey

log = logging.getLogger("voicetranslate")

APP_TITLE = "Voice Translate"
ICON_PATH = APP_DIR / "icon.ico"
MSG_WAIT = "Подождите…"
MSG_UNEXPECTED = "Непредвиденная ошибка — подробности в журнале voicetranslate.log"

STATE_COLORS = {"idle": "#8a8f98", "recording": "#e53935", "busy": "#f4b400"}
STATE_TITLES = {"idle": "Voice Translate — ожидание", "recording": "Voice Translate — идёт запись",
                "busy": "Voice Translate — обработка"}

STT_ENGINES = {"google": "Google — бесплатно, без ключа",
               "yandex": "Yandex SpeechKit — нужен ключ",
               "whisper": "Whisper — на этом компьютере, без интернета"}
WHISPER_MODELS = {"base": "base — быстрая, ~150 МБ",
                  "small": "small — сбалансированная, ~500 МБ",
                  "medium": "medium — самая точная, ~1,5 ГБ"}
VOICES = {"neural:female": "Естественный, женский (Microsoft, нужен интернет)",
          "neural:male": "Естественный, мужской (Microsoft, нужен интернет)",
          "windows:female": "Голос Windows (без интернета, звучит менее естественно)"}
REPLY_COUNTS = {0: "Авто: короткие ответы — до пяти, длинный — один", 1: "Последний ответ",
                2: "Два последних ответа", 3: "Три последних ответа"}
RATES = {-20: "Медленнее", 0: "Обычная", 20: "Быстрее", 40: "Ещё быстрее"}
TRANSLATORS = {"auto": "Авто: Яндекс, если есть ключ, иначе бесплатный",
               "yandex": "Только Яндекс (нужен ключ)",
               "free": "Только бесплатный (без ключа)"}


def reply_label(lang: str) -> str:
    """Text on the bar's reply button: the language replies are translated into."""
    return (lang or "ru")[:2].upper()


def reply_tip(lang: str) -> str:
    return f"Перевести ответы Claude на {LANGUAGES.get(lang, lang).lower()}"


def _start_daemon(fn: Callable[[], None]) -> None:
    threading.Thread(target=fn, daemon=True, name="vt-worker").start()


# ---------------------------------------------------------------- logic (no Tk)

class Controller:
    """Record/text flow and the busy flag. `ui` gets set_state / show_message / show_result from any thread."""

    def __init__(self, settings: Settings, ui, recorder_factory=Recorder,
                 process_audio=pipeline.process_audio, process_text=pipeline.process_text,
                 inserter=pipeline.insert_text, spawn=_start_daemon, hotkeys=None,
                 save=save_settings, set_autostart=autostart.set_autostart,
                 recognize_audio=pipeline.recognize_audio):
        self.settings = settings
        self.ui = ui
        self.recorder_factory = recorder_factory
        self.process_audio = process_audio
        self.process_text = process_text
        self.inserter = inserter
        self.spawn = spawn
        self.hotkeys = hotkeys
        self.save = save
        self.set_autostart = set_autostart
        self.recognize_audio = recognize_audio
        self._dictation = None     # callback(text) when the current recording dictates into the input bar
        self._lock = threading.Lock()
        self._state = "idle"
        self._recorder = None

    @property
    def state(self) -> str:
        return self._state

    def _set_state(self, state: str) -> None:
        self._state = state
        self.ui.set_state(state)

    # --- recording ---
    def toggle_record(self) -> None:
        with self._lock:
            state = self._state
        if state == "busy":
            self.ui.show_message("info", MSG_WAIT)
        elif state == "recording":
            self.stop_recording()
        else:
            self.start_recording()

    def start_recording(self, dictation: Callable[[str], None] | None = None) -> None:
        """dictation=None: the recording is translated and pasted (hotkey). Otherwise the recognised text goes
        to dictation(text) — the input bar puts it into its field."""
        with self._lock:
            if self._state != "idle":
                return
            rec = self.recorder_factory(sample_rate=16000, max_seconds=self.settings.max_record_seconds,
                                        on_autostop=self._on_autostop)
            try:
                rec.start()
            except VTError as e:
                self.ui.show_message("error", str(e))
                return
            self._recorder = rec
            self._dictation = dictation
            self._set_state("recording")
        if dictation is None:
            key = normalize_hotkey(self.settings.hotkey_record)
            how = f"Нажмите {pretty_hotkey(key)} ещё раз" if key else "Выберите «Записать» в меню значка ещё раз"
            self.ui.show_message("progress", f"Идёт запись… {how}, чтобы закончить")

    def _on_autostop(self) -> None:
        self.stop_recording()

    def _take_recording(self):
        with self._lock:
            if self._state != "recording" or self._recorder is None:
                return None, None
            rec, self._recorder = self._recorder, None
            dictation, self._dictation = self._dictation, None
            self._set_state("busy")
        return rec.stop(), dictation

    def stop_recording(self) -> None:
        pcm, dictation = self._take_recording()
        if pcm is None:
            return
        if dictation is not None:
            self.ui.show_message("progress", "Распознаю…")
            self.spawn(lambda: self._dictate(pcm, dictation))
            return
        self.ui.show_message("progress", "Распознаю и перевожу…")
        self.spawn(lambda: self._work(lambda s, ins: self.process_audio(pcm, s, inserter=ins)))

    def stop_and_send(self, typed: str, on_sent: Callable[[], None] | None = None) -> None:
        """Enter in the input bar while recording: recognise, add to the typed text, translate and paste —
        one background job, so nothing sees a half-finished state."""
        pcm, _dictation = self._take_recording()
        if pcm is None:
            return
        self.ui.show_message("progress", "Распознаю и перевожу…")

        def job(s, ins):
            speech = self.recognize_audio(pcm, s)
            return self.process_text(pipeline.join_text(typed, speech), s, inserter=ins)

        self.spawn(lambda: self._work(job, on_sent))

    def _dictate(self, pcm: bytes, dictation: Callable[[str], None]) -> None:
        try:
            text = self.recognize_audio(pcm, self.settings)
            self.ui.show_message("done", "Готово — проверьте текст и нажмите Enter")   # ends «Распознаю…»
            dictation(text)
        except VTError as e:
            self.ui.show_message("error", str(e))
        except Exception:
            log.exception("dictation failed")
            self.ui.show_message("error", MSG_UNEXPECTED)
        finally:
            with self._lock:
                self._set_state("idle")

    # --- typed text ---
    def submit_text(self, text: str, on_sent: Callable[[], None] | None = None) -> bool:
        if not text or not text.strip():
            return False
        with self._lock:
            if self._state != "idle":
                busy = True
            else:
                busy = False
                self._set_state("busy")
        if busy:
            self.ui.show_message("info", MSG_WAIT)
            return False
        self.ui.show_message("progress", "Перевожу…")
        self.spawn(lambda: self._work(lambda s, ins: self.process_text(text, s, inserter=ins), on_sent))
        return True

    def _work(self, job, on_sent: Callable[[], None] | None = None) -> None:
        """on_sent() runs only when the translation was really pasted (the input bar then clears its field)."""
        s = self.settings
        insert_error: list[str] = []

        def ins(text: str, target: str = "claude") -> None:
            try:
                self.inserter(text, target=target)
            except InsertError as e:   # keep the result: the translation is still shown and in the clipboard
                insert_error.append(str(e))

        try:
            r = job(s, ins)
            self.ui.show_result(r.original, r.translated, r.translator_used,
                                insert_error[0] if insert_error else None)
            if on_sent is not None and not insert_error:
                on_sent()
        except VTError as e:
            self.ui.show_message("error", str(e))
        except Exception:
            log.exception("worker failed")
            self.ui.show_message("error", MSG_UNEXPECTED)
        finally:
            with self._lock:
                self._set_state("idle")

    # --- settings ---
    def apply_settings(self, new: Settings) -> None:
        """Applies without restart. Raises VTError and keeps the old settings if anything is invalid."""
        old = self.settings
        if self.hotkeys is not None:
            self.hotkeys.register_map(hotkey_map(new))
        try:
            if new.autostart != old.autostart and self.set_autostart is not None:
                self.set_autostart(new.autostart)
            try:
                self.save(new)
            except OSError:
                raise VTError("Не удалось сохранить настройки") from None
        except VTError:
            if self.hotkeys is not None:
                self.hotkeys.register_map(hotkey_map(old))
            raise
        self.settings = new


HOTKEY_DEBOUNCE = 0.4  # seconds between two accepted presses of the same combination


class HotkeyManager:
    """Global hotkeys via `keyboard`. register() is all-or-nothing: on error the previous pair stays.

    keyboard 0.13.5 calls a hotkey callback on every KEY_DOWN, including OS auto-repeat while the
    combination is held (and trigger_on_release does not work for non-suppressed hotkeys there).
    So each combination fires once per physical press: after firing it is ignored until any key
    is released, and also for HOTKEY_DEBOUNCE seconds against contact bounce.
    """

    def __init__(self, on_record: Callable[[], None], on_text: Callable[[], None], backend=None,
                 clock: Callable[[], float] = time.monotonic, on_reply: Callable[[], None] | None = None,
                 actions: dict[str, Callable[[], None]] | None = None):
        # action -> callback; register_map() takes {action: combination}, "" = no key for that action
        self.callbacks: dict[str, Callable[[], None]] = {"record": on_record, "text": on_text}
        if on_reply is not None:
            self.callbacks["reply"] = on_reply
        self.callbacks.update(actions or {})
        self._backend = backend
        self._clock = clock
        self._handles: list = []
        self._release_hook = None
        self._held: set[str] = set()
        self._last_fire: dict[str, float] = {}
        self._guard_lock = threading.Lock()
        self.current: tuple[str, ...] | None = None

    def _once_per_press(self, combo: str, cb: Callable[[], None]) -> Callable[[], None]:
        def fire() -> None:
            now = self._clock()
            with self._guard_lock:
                if combo in self._held:
                    return
                last = self._last_fire.get(combo)
                if last is not None and now - last < HOTKEY_DEBOUNCE:
                    return
                self._held.add(combo)
                self._last_fire[combo] = now
            cb()
        return fire

    def _on_key_release(self, _event=None) -> None:
        with self._guard_lock:
            self._held.clear()

    def _kb(self):
        if self._backend is None:
            import keyboard
            self._backend = keyboard
        return self._backend

    def _remove_all(self) -> None:
        kb = self._kb()
        for h in self._handles:
            try:
                kb.remove_hotkey(h)
            except Exception:
                pass
        self._handles = []
        if self._release_hook is not None:
            try:
                kb.unhook(self._release_hook)
            except Exception:
                pass
            self._release_hook = None
        with self._guard_lock:
            self._held.clear()

    def _add(self, key: tuple[tuple[str, str], ...]) -> None:
        if not key:
            return
        kb = self._kb()
        if self._release_hook is None:
            self._release_hook = kb.on_release(self._on_key_release)
        for action, combo in key:
            try:
                self._handles.append(kb.add_hotkey(combo, self._once_per_press(combo, self.callbacks[action])))
            except Exception:
                raise VTError(f"Некорректная комбинация клавиш «{combo}» — оставлены прежние") from None

    def register(self, record: str, text: str, reply: str = "") -> None:
        self.register_map({"record": record, "text": text, "reply": reply})

    def register_map(self, combos: dict[str, str]) -> None:
        """{action: combination}; an empty combination = the action has no key. All-or-nothing."""
        combos = {a: normalize_hotkey(c) for a, c in combos.items() if a in self.callbacks}
        combos = {a: c for a, c in combos.items() if c}
        problem = hotkey_conflict(combos) or next((hotkey_problem(c) for c in combos.values() if hotkey_problem(c)),
                                                  None)
        if problem:
            raise VTError(f"{problem} — оставлены прежние клавиши")
        key = tuple((a, combos[a]) for a in self.callbacks if a in combos)
        if self.current == key and (self._handles or not key):
            return
        old = self.current
        self._remove_all()
        try:
            self._add(key)
        except VTError:
            self._remove_all()
            if old is not None:
                self._add(old)
            raise
        self.current = key

    def unregister_all(self) -> None:
        if self._handles or self._release_hook is not None:
            self._remove_all()
        self.current = None


# ---------------------------------------------------------------- icons

def make_icon_image(state: str = "idle", size: int = 64):
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, size - 2, size - 2), fill=STATE_COLORS.get(state, STATE_COLORS["idle"]))
    u = size / 64.0
    white = (255, 255, 255, 255)
    d.rounded_rectangle((25 * u, 12 * u, 39 * u, 38 * u), radius=7 * u, fill=white)   # microphone
    d.arc((18 * u, 22 * u, 46 * u, 46 * u), start=0, end=180, fill=white, width=max(1, int(3 * u)))
    d.line((32 * u, 46 * u, 32 * u, 52 * u), fill=white, width=max(1, int(3 * u)))
    d.line((24 * u, 52 * u, 40 * u, 52 * u), fill=white, width=max(1, int(3 * u)))
    return img


def write_icon_file(path: Path = ICON_PATH) -> Path | None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        make_icon_image("idle", 256).save(path, format="ICO", sizes=[(16, 16), (32, 32), (48, 48), (256, 256)])
        return path
    except Exception:
        log.exception("icon not written")
        return None


def create_desktop_shortcut() -> Path:
    icon = write_icon_file()
    lnk = autostart.desktop_dir() / autostart.LNK_NAME
    autostart.create_shortcut(lnk, icon=icon)
    return lnk


# ---------------------------------------------------------------- Win32 helpers for Tk windows

def _hwnd_of(win) -> int:
    try:
        return int(win.wm_frame(), 16)
    except Exception:
        return 0


def _make_no_activate(win) -> None:
    """Tool window that never takes focus away from Claude (WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)."""
    import ctypes
    hwnd = _hwnd_of(win)
    if not hwnd:
        return
    GWL_EXSTYLE, WS_EX_TOOLWINDOW, WS_EX_NOACTIVATE, WS_EX_TOPMOST = -20, 0x80, 0x08000000, 0x08
    u = ctypes.windll.user32
    style = u.GetWindowLongW(hwnd, GWL_EXSTYLE)
    u.SetWindowLongW(hwnd, GWL_EXSTYLE, style | WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST)


def _work_area(root) -> tuple[int, int, int, int]:
    try:
        import ctypes
        from ctypes import wintypes
        r = wintypes.RECT()
        if ctypes.windll.user32.SystemParametersInfoW(0x30, 0, ctypes.byref(r), 0):
            return r.left, r.top, r.right, r.bottom
    except Exception:
        pass
    return 0, 0, root.winfo_screenwidth(), root.winfo_screenheight() - 48


# ---------------------------------------------------------------- Tk windows

BG = "#202124"
FG = "#e8eaed"
MUTED = "#9aa0a6"
ERR = "#ff7b72"
OK = "#7ee787"
WARN = "#f2cc60"         # something failed, but the program coped


WELCOME_MS = 20000         # the start message: long enough to read it and note the keys
HOVER_LEAVE_MS = 4000      # a message held by the mouse goes away this long after the mouse leaves
CLOSE_HINT = "Закроется через 20 секунд · наведите мышь — подождёт, щёлкните — закроется"


WELCOME_TEXTS = {"record": "начать или закончить запись", "text": "окно для ввода текста",
                 "reply": "перевести скопированный текст", "last_reply": "перевести ответ Claude",
                 "speak": "читать перевод вслух / остановить", "bar": "показать / скрыть строку ввода"}


def welcome_lines(s) -> list[str]:
    """The keys that are set, one line each (actions without a key are not listed)."""
    lines = [f"{pretty_hotkey(combo)} — {WELCOME_TEXTS[a]}" for a, combo in hotkey_map(s).items() if combo]
    return lines + ["Кнопка «💬» в строке — перевести ответ Claude"]


class StatusWindow:
    """Small always-on-top panel in the bottom-right corner. Mapped once, then moved on/off screen so that
    showing it never activates it (no focus theft from Claude)."""

    OFFSCREEN = "+-32000+-32000"

    def __init__(self, root):
        import tkinter as tk
        self.root = root
        w = self.win = tk.Toplevel(root)
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=BG, highlightthickness=1, highlightbackground="#3c4043")
        pad = dict(bg=BG, anchor="w", justify="left", wraplength=400)
        self.title = tk.Label(w, font=("Segoe UI", 10, "bold"), fg=FG, **pad)
        self.line1 = tk.Label(w, font=("Segoe UI", 9), fg=MUTED, **pad)
        self.line2 = tk.Label(w, font=("Segoe UI", 11), fg=FG, **pad)
        self.line3 = tk.Label(w, font=("Segoe UI", 9), fg=MUTED, **pad)
        for lbl in (self.title, self.line1, self.line2, self.line3):
            lbl.bind("<Button-1>", lambda e: self.hide())
        w.bind("<Button-1>", lambda e: self.hide())
        w.bind("<Enter>", lambda e: self._pointer_in())
        w.bind("<Leave>", lambda e: self._pointer_out() if e.widget is w else None)
        w.geometry(self.OFFSCREEN)
        w.update_idletasks()
        _make_no_activate(w)
        self._timer = None
        self._progress: str | None = None
        self.visible = False

    def _set(self, title: str, l1: str = "", l2: str = "", l3: str = "", title_fg: str = FG, l3_fg: str = MUTED,
             wide: bool = False):
        wrap = 560 if wide else 400
        for lbl in (self.title, self.line1, self.line2, self.line3):
            lbl.config(wraplength=wrap)
        self.title.config(text=title, fg=title_fg)
        self.line1.config(text=l1)
        self.line2.config(text=l2)
        self.line3.config(text=l3, fg=l3_fg)
        for lbl in (self.title, self.line1, self.line2, self.line3):
            lbl.pack_forget()
        self.title.pack(fill="x", padx=12, pady=(10, 2))
        shown = [lbl for lbl in (self.line1, self.line2, self.line3) if lbl.cget("text")]
        for i, lbl in enumerate(shown):
            lbl.pack(fill="x", padx=12, pady=(0, 10 if i == len(shown) - 1 else 2))
        if not shown:
            self.title.pack_configure(pady=(10, 10))
        self.win.update_idletasks()
        width = max(260, min(wrap + 24, self.win.winfo_reqwidth()))
        height = self.win.winfo_reqheight()
        left, top, right, bottom = _work_area(self.root)
        self.win.geometry(f"{width}x{height}+{right - width - 16}+{bottom - height - 16}")
        self.visible = True

    def _schedule_hide(self, ms: int | None) -> None:
        if self._timer is not None:
            self.root.after_cancel(self._timer)
            self._timer = None
        if ms:
            self._timer = self.root.after(ms, self._timeout)

    def _timeout(self) -> None:
        self._timer = None
        if self._progress:
            self._set(self._progress)
        else:
            self.hide()

    def hide(self) -> None:
        self.win.geometry(self.OFFSCREEN)
        self.visible = False

    def show_message(self, kind: str, text: str) -> None:
        if kind == "progress":
            self._progress = text
            self._set(text)
            self._schedule_hide(None)
        elif kind == "error":
            self._progress = None
            self._set("Ошибка", l2=text, l3=CLOSE_HINT, title_fg=ERR)
            self.line2.config(fg=ERR)
            self._schedule_hide(WELCOME_MS)
            self._hold_if_pointer_inside()
        elif kind == "done":
            # the end of a job that showed a progress message: the progress must not come back afterwards
            self._progress = None
            self._set(text)
            self._schedule_hide(4000)
        else:
            # "info" during a job (e.g. «Подождите…»): the progress message comes back after it
            self._set(text)
            self._schedule_hide(2500 if self._progress else 4000)

    def show_notice(self, title: str, text: str) -> None:
        """Something did not work but the program coped (e.g. another voice reads): a yellow title, the reason,
        the same rules as errors — WELCOME_MS, waits under the mouse, a click closes. A job in progress is kept."""
        self.line2.config(fg=FG)
        self._set(title, l2=text, l3=CLOSE_HINT, title_fg=WARN)
        self._schedule_hide(WELCOME_MS)
        self._hold_if_pointer_inside()

    def show_welcome(self, title: str, lines: list[str], hint: str, ms: int = WELCOME_MS) -> None:
        """The message at program start: stays WELCOME_MS, and does not go away while the mouse is over it."""
        self._progress = None
        self.line2.config(fg=FG)
        self._set(title, l2="\n".join(lines), l3=hint, title_fg=OK, wide=True)
        self._schedule_hide(ms)
        self._hold_if_pointer_inside()

    def _hold_if_pointer_inside(self) -> None:
        """A new message appearing right under the mouse waits too (no Enter event comes then)."""
        try:
            x, y = self.win.winfo_pointerxy()
            wx, wy = self.win.winfo_rootx(), self.win.winfo_rooty()
            if wx <= x < wx + self.win.winfo_width() and wy <= y < wy + self.win.winfo_height():
                self._pointer_in()
        except Exception:
            pass

    def _pointer_in(self) -> None:
        if self.visible and self._timer is not None:
            self._schedule_hide(None)
            self._held = True

    def _pointer_out(self) -> None:
        if self.visible and getattr(self, "_held", False):
            self._held = False
            self._schedule_hide(HOVER_LEAVE_MS)

    def show_result(self, original: str, translated: str, translator_used: str, error: str | None) -> None:
        self._progress = None
        self.line2.config(fg=FG)
        # the same rules as the start message: WELCOME_MS, held under the mouse, a click closes
        if error:
            self._set("Перевод готов, но не вставлен", l1=original, l2=translated, l3=f"{error}\n{CLOSE_HINT}",
                      title_fg=ERR, l3_fg=ERR)
        else:
            self._set("Вставлено", l1=original, l2=translated,
                      l3=f"Переводчик: {translator_used}\n{CLOSE_HINT}", title_fg=OK)
        self._schedule_hide(WELCOME_MS)
        self._hold_if_pointer_inside()


class UpdateWindow:
    """«Доступна новая версия» in the bottom-right corner: «Обновить» / «Позже» / «Пропустить эту версию».
    Same rules as the other messages: goes away after WELCOME_MS, waits while the mouse is over it.
    While downloading it shows the percentage and stays until the installer starts or an error is shown."""

    def __init__(self, root, on_update: Callable[[], None], on_skip: Callable[[], None]):
        import tkinter as tk
        self.root = root
        w = self.win = tk.Toplevel(root)
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        w.configure(bg=BG, highlightthickness=1, highlightbackground="#3c4043")
        pad = dict(bg=BG, anchor="w", justify="left", wraplength=400)
        self.title = tk.Label(w, font=("Segoe UI", 10, "bold"), fg=OK, **pad)
        self.title.pack(fill="x", padx=12, pady=(10, 2))
        self.text = tk.Label(w, font=("Segoe UI", 10), fg=FG, **pad)
        self.text.pack(fill="x", padx=12, pady=(0, 6))
        self.buttons = tk.Frame(w, bg=BG)
        self.buttons.pack(fill="x", padx=12, pady=(0, 6))
        self.update_btn = self._button("Обновить", on_update, primary=True)
        self.later_btn = self._button("Позже", self.hide)
        self.skip_btn = self._button("Пропустить эту версию", on_skip)
        self.hint = tk.Label(w, font=("Segoe UI", 9), fg=MUTED, **pad)
        self.hint.pack(fill="x", padx=12, pady=(0, 10))
        w.bind("<Enter>", lambda e: self._schedule_hide(None))
        w.bind("<Leave>", lambda e: self._schedule_hide(HOVER_LEAVE_MS) if e.widget is w and self._closable else None)
        self._timer = None
        self._closable = True
        self.visible = False
        self._first = True

    def _button(self, text, cmd, primary: bool = False):
        import tkinter as tk
        bg = "#8ab4f8" if primary else "#3c4043"
        fg = "#202124" if primary else FG
        b = tk.Label(self.buttons, text=text, bg=bg, fg=fg, font=("Segoe UI", 9, "bold" if primary else "normal"),
                     padx=10, pady=3, cursor="hand2")
        b.pack(side="left", padx=(0, 6))
        b.bind("<ButtonRelease-1>", lambda e: cmd())
        return b

    def _place(self) -> None:
        self.win.update_idletasks()
        width = max(320, self.win.winfo_reqwidth())
        height = self.win.winfo_reqheight()
        left, top, right, bottom = _work_area(self.root)
        self.win.geometry(f"{width}x{height}+{right - width - 16}+{bottom - height - 16}")
        self.win.deiconify()
        if self._first:
            self._first = False
            _make_no_activate(self.win)
        self.win.lift()
        self.visible = True

    def _schedule_hide(self, ms: int | None) -> None:
        if self._timer is not None:
            self.root.after_cancel(self._timer)
            self._timer = None
        if ms and self._closable:
            self._timer = self.root.after(ms, self.hide)

    def offer(self, version: str, current: str) -> None:
        self._closable = True
        self.win.unbind("<Button-1>")            # set by error(): a click there closes; here the buttons act
        self.title.config(text=f"Доступна новая версия {version}", fg=OK)
        self.text.config(text=f"Сейчас у вас {current}. Обновление скачается с GitHub, затем откроется "
                              "обычный установщик; настройки и клавиши сохранятся.", fg=FG)
        self.buttons.pack(fill="x", padx=12, pady=(0, 6), before=self.hint)
        self.hint.config(text="Окно закроется само через 20 секунд. Наведите мышь — подождёт")
        self._place()
        self._schedule_hide(WELCOME_MS)

    def progress(self, pct: int) -> None:
        self._closable = False
        self._schedule_hide(None)
        self.buttons.pack_forget()
        self.title.config(text="Скачиваю обновление…", fg=OK)
        self.text.config(text=f"{pct} %", fg=FG)
        self.hint.config(text="Когда файл скачается и пройдёт проверку, программа закроется и откроется установщик")
        self._place()

    def error(self, text: str) -> None:
        self._closable = True
        self.buttons.pack_forget()
        self.title.config(text="Обновление не удалось", fg=ERR)
        self.text.config(text=text, fg=ERR)
        self.hint.config(text=CLOSE_HINT)
        self.win.bind("<Button-1>", lambda e: self.hide())
        self._place()
        self._schedule_hide(WELCOME_MS)

    def hide(self) -> None:
        self._schedule_hide(None)
        self.win.withdraw()
        self.visible = False

    def destroy(self) -> None:
        try:
            self.win.destroy()
        except Exception:
            pass


class TextWindow:
    """Typed-text input. Ctrl+Enter — translate and paste, Esc — close."""

    def __init__(self, root, app: "App"):
        import tkinter as tk
        from tkinter import ttk
        self.app = app
        w = self.win = tk.Toplevel(root)
        w.title("Voice Translate — ввод текста")
        w.attributes("-topmost", True)
        w.protocol("WM_DELETE_WINDOW", self.hide)
        frame = ttk.Frame(w, padding=10)
        frame.pack(fill="both", expand=True)
        self.caption = ttk.Label(frame, text="")
        self.caption.pack(anchor="w")
        self.text = tk.Text(frame, width=64, height=7, wrap="word", font=("Segoe UI", 11), undo=True)
        self.text.pack(fill="both", expand=True, pady=6)
        self.hint = ttk.Label(frame, text="Ctrl+Enter — перевести и вставить · Esc — закрыть")
        self.hint.pack(anchor="w")
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(8, 0))
        ttk.Button(buttons, text="Закрыть", command=self.hide).pack(side="right")
        ttk.Button(buttons, text="Перевести и вставить", command=self.submit).pack(side="right", padx=6)
        for widget in (w, self.text):
            widget.bind("<Control-Return>", self._on_ctrl_enter)
            widget.bind("<Control-KP_Enter>", self._on_ctrl_enter)
            widget.bind("<Escape>", lambda e: (self.hide(), "break")[1])
        w.withdraw()

    def _on_ctrl_enter(self, event=None):
        self.submit()
        return "break"

    def show(self) -> None:
        s = self.app.controller.settings
        src, dst = LANGUAGES.get(s.source_lang, s.source_lang), LANGUAGES.get(s.target_lang, s.target_lang)
        self.caption.config(text=f"Текст ({src} → {dst}):")
        self.hint.config(text="Ctrl+Enter — перевести и вставить · Esc — закрыть", foreground="")
        w = self.win
        w.deiconify()
        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry(f"+{(sw - w.winfo_width()) // 2}+{(sh - w.winfo_height()) // 3}")
        w.lift()
        try:
            from .insert import focus_window
            focus_window(_hwnd_of(w))
        except Exception:
            pass
        w.focus_force()
        self.text.focus_set()

    def hide(self) -> None:
        self.win.withdraw()

    def submit(self) -> None:
        text = self.text.get("1.0", "end-1c")
        if not text.strip():
            self.hint.config(text="Введите текст — пустой текст не отправляется", foreground=ERR)
            return
        if self.app.controller.state != "idle":
            self.app.controller.ui.show_message("info", MSG_WAIT)
            return
        # hide BEFORE pasting: the target window has to get the focus back
        self.hide()
        self.win.update()
        if self.app.controller.submit_text(text):
            self.text.delete("1.0", "end")
        else:
            self.show()


class HotkeyEditor:
    """Settings rows «action — keys — Изменить / Убрать / По умолчанию». «Изменить» waits for the user to press
    the keys in the settings window (the program's own hotkeys are paused meanwhile); Esc cancels."""

    def __init__(self, f, win, app: "App", row: int):
        from tkinter import ttk
        self.win, self.app = win, app
        self.values = dict(hotkey_map(app.controller.settings))
        self.defaults = hotkey_map(Settings())
        self.capturing: str | None = None
        self.mods: set[str] = set()
        self.labels = {}
        for action, (_field, label) in ACTIONS.items():
            ttk.Label(f, text=label).grid(row=row, column=0, sticky="w", padx=(0, 10), pady=2)
            cell = ttk.Frame(f)
            cell.grid(row=row, column=1, sticky="ew", pady=2)
            value = ttk.Label(cell, text="", width=24, relief="sunken", padding=(6, 2))
            value.pack(side="left")
            self.labels[action] = value
            ttk.Button(cell, text="Изменить", width=9, command=lambda a=action: self.start(a)).pack(side="left", padx=(6, 0))
            ttk.Button(cell, text="Убрать", width=7, command=lambda a=action: self.set(a, "")).pack(side="left", padx=(4, 0))
            ttk.Button(cell, text="По умолчанию", command=lambda a=action: self.set(a, self.defaults[a])).pack(
                side="left", padx=(4, 0))
            row += 1
        self.message = ttk.Label(f, text="", foreground=ERR, wraplength=520)
        self.message.grid(row=row, column=0, columnspan=2, sticky="w")
        self.next_row = row + 1
        self.refresh()

    def fields(self) -> dict[str, str]:
        return {field: self.values.get(a, "") for a, (field, _label) in ACTIONS.items()}

    def refresh(self) -> None:
        for action, lbl in self.labels.items():
            if action != self.capturing:
                lbl.config(text=pretty_hotkey(self.values.get(action, "")))

    def set(self, action: str, combo: str) -> bool:
        self.cancel()
        problem = hotkey_problem(combo) or hotkey_conflict({**self.values, action: combo})
        self.message.config(text=problem or "")
        if problem:
            return False
        self.values[action] = combo
        self.refresh()
        return True

    def start(self, action: str) -> None:
        self.cancel()
        self.capturing, self.mods = action, set()
        self.message.config(text="")
        self.labels[action].config(text="Нажмите клавиши… (Esc — отмена)")
        if self.app.hotkeys is not None:
            self.app.hotkeys.unregister_all()          # pressing a current hotkey must not start it now
        self.win.bind("<KeyPress>", self._press)
        self.win.bind("<KeyRelease>", self._release)
        self.win.focus_force()

    def _press(self, e) -> str:
        from .hotkeys import VK_ESCAPE, combo_from_keys, modifier_of
        if not self.capturing:
            return ""
        vk = int(e.keycode)
        if vk == VK_ESCAPE:
            self.cancel()
            return "break"
        mod = modifier_of(vk)
        if mod:
            self.mods.add(mod)
            held = [m for m in MODIFIERS if m in self.mods]
            self.labels[self.capturing].config(text=pretty_hotkey("+".join(held)) + "+…")
            return "break"
        combo = combo_from_keys(self.mods, vk)
        if combo is None:
            self.message.config(text="Эту клавишу назначить нельзя — выберите другую")
            return "break"
        problem = hotkey_problem(combo) or hotkey_conflict({**self.values, self.capturing: combo})
        if problem:
            self.message.config(text=problem)
            return "break"
        self.values[self.capturing] = combo
        self.cancel()
        return "break"

    def _release(self, e) -> str:
        from .hotkeys import modifier_of
        mod = modifier_of(int(e.keycode))
        if mod:
            self.mods.discard(mod)
        return "break" if self.capturing else ""

    def cancel(self) -> None:
        """Stop waiting for keys; the saved hotkeys work again."""
        if not self.capturing:
            return
        self.capturing = None
        try:
            self.win.unbind("<KeyPress>")
            self.win.unbind("<KeyRelease>")
        except Exception:
            pass
        self.refresh()
        if self.app.hotkeys is not None:
            try:
                self.app.hotkeys.register_map(hotkey_map(self.app.controller.settings))
            except VTError:
                log.exception("hotkeys not restored after capture")


class SettingsWindow:
    def __init__(self, root, app: "App"):
        import tkinter as tk
        from tkinter import ttk
        self.app = app
        self.root = root
        s = app.controller.settings
        w = self.win = tk.Toplevel(root)
        w.title("Voice Translate — настройки")
        w.resizable(False, False)
        w.protocol("WM_DELETE_WINDOW", self.close)
        # two tabs: everything else / keys (all in one page the window was taller than many screens)
        tabs = ttk.Notebook(w)
        tabs.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        f = ttk.Frame(tabs, padding=14)
        f.columnconfigure(1, weight=1)
        keys_tab = ttk.Frame(tabs, padding=14)
        keys_tab.columnconfigure(1, weight=1)
        tabs.add(f, text="Основные")
        tabs.add(keys_tab, text="Клавиши")
        self._row = 0

        lang_names = [f"{name} ({code})" for code, name in LANGUAGES.items()]
        self._lang_codes = list(LANGUAGES)

        def row(label, widget, hint=None):
            ttk.Label(f, text=label).grid(row=self._row, column=0, sticky="w", padx=(0, 10), pady=3)
            widget.grid(row=self._row, column=1, sticky="ew", pady=3)
            self._row += 1
            if hint:
                ttk.Label(f, text=hint, foreground=MUTED).grid(row=self._row, column=1, sticky="w")
                self._row += 1

        def combo(values, current):
            v = tk.StringVar(value=current)
            cb = ttk.Combobox(f, textvariable=v, values=values, state="readonly", width=44)
            cb.bind("<MouseWheel>", lambda e: "break")      # scrolling over a list must not change it
            return v, cb

        def section(text):
            ttk.Label(f, text=text, font=("Segoe UI", 10, "bold")).grid(
                row=self._row, column=0, columnspan=2, sticky="w", pady=(10, 2))
            self._row += 1

        section("Языки")
        self.src_var, src = combo(lang_names, self._lang_label(s.source_lang))
        row("С какого языка", src)
        self.dst_var, dst = combo(lang_names, self._lang_label(s.target_lang))
        row("На какой язык", dst)

        section("Распознавание речи")
        self.engine_var, self.engine_cb = combo(list(STT_ENGINES.values()), STT_ENGINES.get(s.stt_engine, ""))
        row("Способ распознавания", self.engine_cb)
        self.model_var, self.model_cb = combo(list(WHISPER_MODELS.values()), WHISPER_MODELS.get(s.whisper_model, ""))
        row("Модель Whisper", self.model_cb, "Скачивается один раз при выборе распознавания на компьютере")
        self.progress = ttk.Label(f, text="", wraplength=380)
        self.progress.grid(row=self._row, column=0, columnspan=2, sticky="w")
        self._row += 1
        self.engine_cb.bind("<<ComboboxSelected>>", lambda e: self._engine_changed())
        self.model_cb.bind("<<ComboboxSelected>>", lambda e: self._engine_changed())
        self._prev_engine = s.stt_engine
        self._prev_model = s.whisper_model

        section("Перевод")
        self.tr_var, tr = combo(list(TRANSLATORS.values()), TRANSLATORS.get(s.translator, ""))
        row("Переводчик", tr)
        self.key_var = tk.StringVar(value=s.yandex_api_key)
        self.key_entry = ttk.Entry(f, textvariable=self.key_var, show="•", width=46)
        row("API-ключ Yandex Cloud", self.key_entry, "Хранится зашифрованным средствами Windows")
        self.show_key = tk.BooleanVar(value=False)
        ttk.Checkbutton(f, text="Показать ключ", variable=self.show_key,
                        command=lambda: self.key_entry.config(show="" if self.show_key.get() else "•")
                        ).grid(row=self._row, column=1, sticky="w")
        self._row += 1
        self.folder_var = tk.StringVar(value=s.yandex_folder_id)
        row("Идентификатор каталога (необязательно)", ttk.Entry(f, textvariable=self.folder_var, width=46))

        section("Вставка")
        self.target_var = tk.StringVar(value=s.insert_target)
        tf = ttk.Frame(f)
        ttk.Radiobutton(tf, text="В Claude Desktop", value="claude", variable=self.target_var).pack(side="left")
        ttk.Radiobutton(tf, text="В активное окно", value="active", variable=self.target_var).pack(
            side="left", padx=12)
        row("Куда вставлять", tf)

        ttk.Label(keys_tab, text="«Изменить» — и нажмите нужные клавиши: сочетание (например, Ctrl+Shift+F9) "
                  "или одну клавишу (F8). Esc — отмена. «Убрать» — действие без клавиши.",
                  foreground=MUTED, wraplength=560).grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        self.keys = HotkeyEditor(keys_tab, w, app, 1)

        section("Запуск")
        self.max_var = tk.StringVar(value=str(s.max_record_seconds))
        row("Остановить запись через, секунд", ttk.Spinbox(f, from_=5, to=3600, textvariable=self.max_var, width=10))
        try:
            auto_on = autostart.is_autostart_enabled()
        except Exception:
            auto_on = s.autostart
        self.auto_var = tk.BooleanVar(value=auto_on)
        self._auto_initial = auto_on
        ttk.Checkbutton(f, text="Запускать вместе с Windows", variable=self.auto_var).grid(
            row=self._row, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self._row += 1
        self.float_var = tk.BooleanVar(value=s.float_button)
        ttk.Checkbutton(f, text="Строка ввода с микрофоном поверх всех окон", variable=self.float_var).grid(
            row=self._row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._row += 1
        self.update_var = tk.BooleanVar(value=s.update_check)
        upd = ttk.Frame(f)
        upd.grid(row=self._row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        ttk.Checkbutton(upd, text="Проверять обновления (GitHub): при запуске и 5 раз в сутки",
                        variable=self.update_var).pack(
            side="left")
        self.update_btn = ttk.Button(upd, text="Проверить сейчас", command=self._check_now)
        self.update_btn.pack(side="left", padx=(10, 0))
        self._row += 1
        self.update_note = ttk.Label(f, text="", foreground=MUTED, wraplength=520)
        self.update_note.grid(row=self._row, column=0, columnspan=2, sticky="w")
        self._row += 1

        section("Перевод ответов Claude (без расхода лимита Claude)")
        self.count_var, count_cb = combo(list(REPLY_COUNTS.values()),
                                         REPLY_COUNTS.get(s.reply_count, REPLY_COUNTS[0]))
        row("Кнопка 💬 переводит", count_cb, "Сколько последних ответов Claude переводить за одно нажатие")
        self.reply_auto_var = tk.BooleanVar(value=s.reply_auto)
        ttk.Checkbutton(f, text="Переводить каждый ответ Claude автоматически", variable=self.reply_auto_var).grid(
            row=self._row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._row += 1
        self.reply_speak_var = tk.BooleanVar(value=s.reply_speak_auto)
        ttk.Checkbutton(f, text="Сразу читать перевод вслух", variable=self.reply_speak_var).grid(
            row=self._row, column=0, columnspan=2, sticky="w", pady=(2, 0))
        self._row += 1
        voice_key = "windows:female" if s.tts_engine == "windows" else f"neural:{s.tts_voice}"
        self.voice_var, voice_cb = combo(list(VOICES.values()), VOICES.get(voice_key, VOICES["neural:female"]))
        row("Голос для чтения вслух", voice_cb,
            "Текст уходит в Microsoft; если он не отвечает — читает голос Google")
        self.rate_var, rate_cb = combo(list(RATES.values()), RATES.get(s.tts_rate, RATES[0]))
        row("Скорость чтения", rate_cb)

        btns = ttk.Frame(w, padding=(14, 10, 14, 14))
        btns.pack(fill="x")
        ttk.Button(btns, text="Отмена", command=self.close).pack(side="right")
        self.save_btn = ttk.Button(btns, text="Сохранить", command=self.save)
        self.save_btn.pack(side="right", padx=6)
        self._busy = False
        self._report_engine_state()
        w.attributes("-topmost", True)
        w.update_idletasks()
        sw, sh = w.winfo_screenwidth(), w.winfo_screenheight()
        w.geometry(f"+{(sw - w.winfo_width()) // 2}+{max(0, (sh - w.winfo_height()) // 3)}")
        w.lift()
        w.focus_force()

    def _lang_label(self, code: str) -> str:
        return f"{LANGUAGES.get(code, code)} ({code})"

    def _code_of(self, label: str) -> str:
        return label.rsplit("(", 1)[-1].rstrip(")") if "(" in label else label

    @staticmethod
    def _key_of(mapping: dict, label: str, default: str) -> str:
        return next((k for k, v in mapping.items() if v == label), default)

    def _engine(self) -> str:
        return self._key_of(STT_ENGINES, self.engine_var.get(), "google")

    def _model(self) -> str:
        return self._key_of(WHISPER_MODELS, self.model_var.get(), "small")

    def _set_progress(self, text: str, color: str = "") -> None:
        if self.win.winfo_exists():
            self.progress.config(text=text, foreground=color)

    def _report_engine_state(self) -> None:
        if self._engine() == "whisper":
            from . import whisper_setup
            if whisper_setup.is_installed() and whisper_setup.model_ready(self._model(), MODELS_DIR):
                self._set_progress("Распознавание на компьютере готово, интернет для него не нужен", OK)
                return
            self._set_progress("Распознавание на компьютере ещё не установлено", ERR)
        else:
            self._set_progress("")

    def _engine_changed(self) -> None:
        engine, model = self._engine(), self._model()
        if engine != "whisper":
            self._prev_engine = engine
            self._set_progress("")
            return
        from . import whisper_setup
        if whisper_setup.is_installed() and whisper_setup.model_ready(model, MODELS_DIR):
            self._prev_engine, self._prev_model = engine, model
            self._report_engine_state()
            return
        self._busy = True
        self.save_btn.state(["disabled"])
        self.engine_cb.state(["disabled"])
        self.model_cb.state(["disabled"])
        self._set_progress("Готовлю распознавание на компьютере…")
        post = self.app.post

        def job():
            try:
                whisper_setup.ensure_ready(model, MODELS_DIR, lambda m: post(self._set_progress, m))
                post(self._whisper_done, None, model)
            except VTError as e:
                post(self._whisper_done, str(e), model)
            except Exception:
                log.exception("whisper setup failed")
                post(self._whisper_done, "Не удалось подготовить распознавание на компьютере", model)

        threading.Thread(target=job, daemon=True, name="vt-whisper").start()

    def _whisper_done(self, error: str | None, model: str) -> None:
        self._busy = False
        if not self.win.winfo_exists():
            return
        self.save_btn.state(["!disabled"])
        self.engine_cb.state(["!disabled", "readonly"])
        self.model_cb.state(["!disabled", "readonly"])
        if error:
            self.engine_var.set(STT_ENGINES[self._prev_engine])
            self.model_var.set(WHISPER_MODELS.get(self._prev_model, WHISPER_MODELS["small"]))
            self._set_progress(error, ERR)
        else:
            self._prev_engine, self._prev_model = "whisper", model
            self._set_progress("Распознавание на компьютере готово, интернет для него не нужен", OK)

    def collect(self) -> Settings:
        try:
            max_s = int(self.max_var.get().strip())
            if not 5 <= max_s <= 3600:
                raise ValueError
        except ValueError:
            raise VTError("Время остановки записи — целое число секунд от 5 до 3600") from None
        cur = self.app.controller.settings
        voice = self._key_of(VOICES, self.voice_var.get(), "neural:female")
        return replace(
            cur,
            source_lang=self._code_of(self.src_var.get()),
            target_lang=self._code_of(self.dst_var.get()),
            stt_engine=self._engine(),
            whisper_model=self._model(),
            translator=self._key_of(TRANSLATORS, self.tr_var.get(), "auto"),
            yandex_api_key=self.key_var.get().strip(),
            yandex_folder_id=self.folder_var.get().strip(),
            insert_target=self.target_var.get(),
            **self.keys.fields(),
            max_record_seconds=max_s,
            autostart=bool(self.auto_var.get()),
            float_button=bool(self.float_var.get()),
            update_check=bool(self.update_var.get()),
            reply_auto=bool(self.reply_auto_var.get()),
            reply_speak_auto=bool(self.reply_speak_var.get()),
            tts_engine=voice.split(":")[0],
            tts_voice=voice.split(":")[1],
            tts_rate=self._key_of(RATES, self.rate_var.get(), 0),
            reply_count=self._key_of(REPLY_COUNTS, self.count_var.get(), 0),
        )

    def save(self) -> None:
        from tkinter import messagebox
        if self._busy:
            return
        try:
            new = self.collect()
            # compare the checkbox with the real shortcut, not with the stored flag
            ctl = self.app.controller
            ctl.settings = replace(ctl.settings, autostart=self._auto_initial)
            ctl.apply_settings(new)
        except VTError as e:
            messagebox.showerror(APP_TITLE, str(e), parent=self.win)
            return
        self.close()
        self.app.sync_button()
        self.app.replies.sync_auto()
        self.app.status.show_message("info", "Настройки сохранены")

    def _check_now(self) -> None:
        self.update_btn.state(["disabled"])
        self.update_note.config(text="Проверяю…", foreground=MUTED)

        def report(text: str, ok: bool) -> None:
            if not self.win.winfo_exists():
                return
            self.update_btn.state(["!disabled"])
            self.update_note.config(text=text, foreground=MUTED if ok else ERR)
        self.app.check_updates(report=report)

    def close(self) -> None:
        self.keys.cancel()
        if self.win.winfo_exists():
            self.win.destroy()
        self.app.settings_window = None


# ---------------------------------------------------------------- app

class TkUi:
    """Controller -> Tk, from any thread."""

    def __init__(self, app: "App"):
        self.app = app

    def set_state(self, state: str) -> None:
        self.app.post(self.app.on_state, state)

    def show_message(self, kind: str, text: str) -> None:
        self.app.post(self.app.status.show_message, kind, text)

    def show_result(self, original, translated, translator_used, error=None) -> None:
        self.app.post(self.app.status.show_result, original, translated, translator_used, error)


class App:
    def __init__(self, settings: Settings):
        import tkinter as tk
        self.queue: queue.Queue = queue.Queue()
        self.errors: list[str] = []
        self.root = tk.Tk()
        self.root.withdraw()
        self.root.title(APP_TITLE)
        self.root.report_callback_exception = self._report_tk_error
        icon = write_icon_file()
        if icon is not None:
            try:
                self.root.iconbitmap(default=str(icon))
            except Exception:
                pass
        self.status = StatusWindow(self.root)
        self.hotkeys = HotkeyManager(self._hotkey_record, self._hotkey_text, on_reply=self._hotkey_reply,
                                     actions={"last_reply": self._hotkey_last_reply, "speak": self._hotkey_speak,
                                              "bar": self._hotkey_bar})
        self.controller = Controller(
            settings, TkUi(self), hotkeys=self.hotkeys,
            set_autostart=lambda on: autostart.set_autostart(on, icon=ICON_PATH))
        self.text_window = TextWindow(self.root, self)
        self.button = self._build_button()
        from .reply_service import ReplyService
        from .speech import Speaker
        from .translate import make_translator
        from .insert import get_clipboard_text
        self.speaker = Speaker(get_settings=lambda: self.controller.settings, post=self.post,
                               alert=lambda title, text: self.status.show_notice(title, text),
                               notify=self._speech_note)
        self._reply_window = None
        self._update_window: UpdateWindow | None = None
        self._update = None            # the newer release found on GitHub (updater.Update)
        self._updating = False
        self._last_update_check: float | None = None     # time.time() of the last automatic check
        self.replies = ReplyService(
            get_settings=lambda: self.controller.settings, post=self.post, window_getter=self.reply_window,
            make_translator=make_translator, get_clipboard=get_clipboard_text)
        self.settings_window: SettingsWindow | None = None
        self.tray = None
        self._images = {}

    # --- threading ---
    def post(self, fn, *args) -> None:
        self.queue.put((fn, args))

    def _pump(self) -> None:
        try:
            while True:
                fn, args = self.queue.get_nowait()
                try:
                    fn(*args)
                except Exception:
                    log.exception("ui callback failed")
                    self.errors.append("ui callback failed")
        except queue.Empty:
            pass
        self.root.after(40, self._pump)

    def _report_tk_error(self, exc, val, tb) -> None:
        log.error("tk callback failed", exc_info=(exc, val, tb))
        self.errors.append(str(val))

    # --- actions (any thread) ---
    def _hotkey_record(self) -> None:
        self.controller.toggle_record()

    def _hotkey_text(self) -> None:
        self.post(self.text_window.show)

    def _hotkey_reply(self) -> None:
        self.replies.translate_clipboard()

    def _hotkey_last_reply(self) -> None:
        self.replies.translate_last_reply()

    def _hotkey_speak(self) -> None:
        def run():
            w = self.reply_window()
            if not w.markdown:
                self.status.show_message("info", "Читать пока нечего: сначала переведите ответ Claude")
                return
            w.show()
            w.toggle_speak()
        self.post(run)

    def _hotkey_bar(self) -> None:
        def run():
            on = not self.controller.settings.float_button
            self._save_quietly(replace(self.controller.settings, float_button=on))
            self.sync_button()
            if not on:
                key = pretty_hotkey(self.controller.settings.hotkey_bar)
                self.status.show_message("info", f"Строка скрыта. Вернуть — {key}")
        self.post(run)

    # --- back-translation of Claude replies ---
    def reply_window(self):
        """Created on first use; main thread only."""
        if self._reply_window is None:
            from .reply_window import ReplyWindow
            b = self.button
            self._reply_window = ReplyWindow(
                self.root, speak=self._speak, stop_speaking=self.speaker.stop, is_speaking=self.speaker.speaking,
                anchor=lambda: (b.win.winfo_x(), b.win.winfo_y(), b.w) if b.visible else None,
                work_area=lambda: _work_area(self.root), scale=b.k)
        return self._reply_window

    def _speak(self, text: str) -> None:
        self.speaker.speak(text, self.controller.settings.source_lang)      # never raises

    def _speech_note(self, text: str) -> None:
        self.reply_window().footer.config(text=text)

    def _bar_reply(self) -> None:
        self.replies.translate_last_reply()

    def open_settings(self) -> None:
        if self.settings_window is not None and self.settings_window.win.winfo_exists():
            self.settings_window.win.deiconify()
            self.settings_window.win.lift()
            self.settings_window.win.focus_force()
            return
        self.settings_window = SettingsWindow(self.root, self)

    # --- floating input bar ---
    def _build_button(self):
        from .input_bar import HEIGHT, WIDTH, InputBar, initial_position
        s = self.controller.settings
        try:
            k = self.root.winfo_fpixels("1i") / 96.0
        except Exception:
            k = 1.0
        k = max(1.0, k)
        pos = initial_position(s.float_x, s.float_y, round(WIDTH * k), round(HEIGHT * k), _work_area(self.root))
        return InputBar(
            self.root, on_mic=self._bar_mic,
            on_submit=self._bar_submit, on_moved=self._button_moved,
            position=pos, work_area=lambda: _work_area(self.root), scale=k,
            on_reply=self._bar_reply, reply_label=reply_label(s.source_lang), reply_tip=reply_tip(s.source_lang),
            reply_counts=REPLY_COUNTS, get_reply_count=lambda: self.controller.settings.reply_count,
            on_reply_count=self.set_reply_count)

    def _bar_mic(self) -> None:
        """Microphone in the bar: start dictation into the field; while recording — stop (text into the field)."""
        ctl = self.controller
        if ctl.state == "idle":
            ctl.start_recording(dictation=lambda text: self.post(self.button.append_text, text))
        else:
            ctl.toggle_record()          # recording -> stop; busy -> "Подождите…"

    def _bar_submit(self, text: str) -> None:
        """Enter in the bar: translate the field and paste it (while recording: stop, add the speech, send)."""
        ctl = self.controller
        clear = lambda: self.post(self.button.clear)     # only after a real paste
        if ctl.state == "recording":
            self._focus_paste_target()
            ctl.stop_and_send(text, on_sent=clear)
        elif ctl.state == "busy":
            self.status.show_message("info", MSG_WAIT)
        elif text.strip():
            self._focus_paste_target()
            ctl.submit_text(text, on_sent=clear)

    def _focus_paste_target(self) -> None:
        """The bar has the keyboard focus; for "paste into the active window" give it back to the window the
        user was in before. (Target "claude" focuses Claude itself.)"""
        if self.controller.settings.insert_target != "active":
            return
        hwnd = self.button.last_foreground
        if hwnd:
            try:
                from .insert import focus_window
                ok = focus_window(hwnd)
                log.info("paste target: window %s, focus %s", hwnd, "ok" if ok else "failed")
            except Exception:
                log.exception("focus back failed")
        else:
            log.info("paste target: no previous window known")

    def _button_moved(self, x: int, y: int) -> None:
        self._save_quietly(replace(self.controller.settings, float_x=x, float_y=y))

    def _save_quietly(self, new: Settings) -> None:
        """Position / visibility: no hotkey re-registration, a failed save only goes to the log."""
        self.controller.settings = new
        try:
            save_settings(new)
        except OSError:
            log.exception("settings not saved")

    def set_reply_count(self, n: int) -> None:
        """Right-click menu of the bar's reply button."""
        self._save_quietly(replace(self.controller.settings, reply_count=n))

    def set_button_visible(self, on: bool) -> None:
        self._save_quietly(replace(self.controller.settings, float_button=on))
        self.sync_button()
        if not on:
            self.status.show_message("info", "Строка скрыта. Чтобы вернуть её: значок программы у часов → «Показать строку ввода»")

    def sync_button(self) -> None:
        lang = self.controller.settings.source_lang
        self.button.set_reply_label(reply_label(lang), reply_tip(lang))
        if self.controller.settings.float_button:
            if not self.button.visible:
                self.button.show()
        elif self.button.visible:
            self.button.hide()
        if self.tray is not None:
            try:
                self.tray.update_menu()
            except Exception:
                pass

    def on_state(self, state: str) -> None:
        try:
            self.button.set_state(state)
        except Exception:
            log.exception("button update failed")
        if self.tray is None:
            return
        try:
            self.tray.icon = self._images.setdefault(state, make_icon_image(state))
            self.tray.title = STATE_TITLES.get(state, APP_TITLE)
            self.tray.update_menu()
        except Exception:
            log.exception("tray update failed")

    # --- tray ---
    def _build_tray(self):
        import pystray
        item = pystray.MenuItem
        menu = pystray.Menu(
            item(lambda i: "Остановить запись" if self.controller.state == "recording" else "Записать",
                 lambda icon, i: self.controller.toggle_record(), default=True),
            item("Ввести текст", lambda icon, i: self.post(self.text_window.show)),
            item("Перевести последний ответ Claude", lambda icon, i: self.replies.translate_last_reply()),
            item("Перевести скопированный текст", lambda icon, i: self.replies.translate_clipboard()),
            item("Настройки", lambda icon, i: self.post(self.open_settings)),
            item(lambda i: "Скрыть строку ввода" if self.controller.settings.float_button
                 else "Показать строку ввода",
                 lambda icon, i: self.post(self.set_button_visible, not self.controller.settings.float_button)),
            pystray.Menu.SEPARATOR,
            item("Выход", lambda icon, i: self.post(self.quit)),
        )
        self._images["idle"] = make_icon_image("idle")
        return pystray.Icon("VoiceTranslate", self._images["idle"], STATE_TITLES["idle"], menu)

    def _register_hotkeys(self) -> None:
        s = self.controller.settings
        try:
            self.hotkeys.register_map(hotkey_map(s))
        except VTError as e:
            defaults = Settings()
            try:
                self.hotkeys.register_map(hotkey_map(defaults))
                self.controller.settings = replace(s, **{f: getattr(defaults, f) for f, _l in ACTIONS.values()})
            except VTError:
                pass
            self.status.show_message("error", f"{e}. Действуют клавиши по умолчанию.")

    def start(self) -> None:
        self.tray = self._build_tray()
        self.tray.run_detached()
        self._register_hotkeys()
        self.sync_button()
        self.replies.sync_auto()
        self.root.after(40, self._pump)
        s = self.controller.settings
        self.status.show_welcome("Voice Translate запущен", welcome_lines(s),
                                 "Окно закроется само через 20 секунд. Наведите мышь — подождёт, щёлкните — закроется")
        from . import updater
        if autostart.is_frozen():                         # from the source code there is nothing to update
            self.root.after(updater.CHECK_DELAY_MS, self._auto_update_check)

    def _auto_update_check(self) -> None:
        """At start and then five times a day while the program runs (setting update_check; off — never).
        Not while an offer is on screen or an update is being downloaded."""
        import time
        from . import updater
        self.root.after(updater.CHECK_TICK_MS, self._auto_update_check)
        if not self.controller.settings.update_check or self._updating:
            return
        if self._update_window is not None and self._update_window.visible:
            return
        now = time.time()
        if updater.check_due(self._last_update_check, now):
            self._last_update_check = now
            self.check_updates()

    # --- updates from GitHub ---
    def check_updates(self, report: Callable[[str, bool], None] | None = None) -> None:
        """Look for a newer release in the background. report(text, ok) — for «Проверить сейчас» in Settings
        (then a skipped version is offered too); without it the check is silent unless there is an update."""
        from . import __version__, updater

        def work():
            try:
                upd = updater.check(__version__)
            except VTError as e:
                if report:
                    self.post(report, str(e), False)
                return
            except Exception:
                log.exception("update check failed")
                if report:
                    self.post(report, updater.MSG_NO_NETWORK, False)
                return
            if upd is None:
                if report:
                    self.post(report, f"У вас последняя версия ({__version__})", True)
                return
            if not report and upd.version == self.controller.settings.update_skip:
                log.info("update %s skipped by the user", upd.version)
                return
            log.info("update available: %s", upd.version)
            self._update = upd
            self.post(lambda: self.update_window().offer(upd.version, __version__))   # Tk: main thread only
            if report:
                self.post(report, f"Доступна версия {upd.version}", True)
        _start_daemon(work)

    def update_window(self) -> "UpdateWindow":
        if self._update_window is None:
            self._update_window = UpdateWindow(self.root, on_update=self._install_update, on_skip=self._skip_update)
        return self._update_window

    def _skip_update(self) -> None:
        if self._update is not None:
            self._save_quietly(replace(self.controller.settings, update_skip=self._update.version))
        self.update_window().hide()

    def _install_update(self) -> None:
        from . import updater
        upd = self._update
        if upd is None or self._updating:
            return
        self._updating = True
        w = self.update_window()
        w.progress(0)

        def work():
            try:
                path = updater.download(upd, progress=lambda pct: self.post(w.progress, pct))
            except VTError as e:
                self.post(self._update_failed, str(e))
                return
            except Exception:
                log.exception("update download failed")
                self.post(self._update_failed, updater.MSG_DOWNLOAD)
                return
            self.post(self._run_installer, path)
        _start_daemon(work)

    def _update_failed(self, text: str) -> None:
        self._updating = False
        self.update_window().error(text)

    def _run_installer(self, path) -> None:
        from . import updater
        try:
            updater.start_installer(path)
        except VTError as e:
            self._update_failed(str(e))
            return
        log.info("installer started: %s; closing so it can replace the program", path)
        self.quit()

    def run(self) -> None:
        self.start()
        self.root.mainloop()

    def quit(self) -> None:
        try:
            self.hotkeys.unregister_all()
        except Exception:
            pass
        try:
            self.controller.stop_recording()
        except Exception:
            pass
        if self.tray is not None:
            try:
                self.tray.stop()
            except Exception:
                pass
        try:
            self.replies.stop()
            self.speaker.stop()
            if self._reply_window is not None:
                self._reply_window.destroy()
            if self._update_window is not None:
                self._update_window.destroy()
        except Exception:
            pass
        try:
            self.button.destroy()
        except Exception:
            pass
        self.root.quit()

    def selftest(self, seconds: float = 2.0) -> int:
        """Bring up tray and all windows, close after `seconds`. Returns the process exit code."""
        def show_all():
            self.status.show_message("info", "Самопроверка…")
            self.text_window.show()
            self.open_settings()
            self.status.show_result("Привет", "Hello", "самопроверка", None)
            self.button.show()
            self.button.append_text("Привет, это самопроверка строки ввода")
            self.button.set_state("recording")
            self.root.after(600, lambda: self.button.set_state("busy"))
            self.root.after(1200, lambda: self.button.set_state("idle"))
            self.reply_window().show_translation(
                "## Самопроверка\nПеревод ответа с `кодом`:\n```\nprint('hi')\n```", "Переводчик: самопроверка")

        self.start()
        self.root.after(300, show_all)
        self.root.after(int(seconds * 1000), self.quit)
        self.root.mainloop()
        try:
            self.root.destroy()
        except Exception:
            pass
        return 1 if self.errors else 0


# ---------------------------------------------------------------- entry point

def _setup_logging() -> None:
    from logging.handlers import RotatingFileHandler
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        h = RotatingFileHandler(APP_DIR / "voicetranslate.log", maxBytes=500_000, backupCount=1, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
    except OSError:
        pass


def _single_instance() -> bool:
    import ctypes
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    App._mutex = kernel32.CreateMutexW(None, False, "Local\\VoiceTranslateSingleInstance")
    return ctypes.get_last_error() != 183   # ERROR_ALREADY_EXISTS


def _enable_dpi_awareness() -> None:
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass


def _message_box(text: str) -> None:
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, text, APP_TITLE, 0x40)
    except Exception:
        pass


def _run_bundled_pip(args: list[str]) -> int:
    """Installed .exe only: `VoiceTranslate.exe --pip install ...` runs the pip bundled inside the exe.
    A windowed exe has no console, so pip's output goes to a log file."""
    try:
        APP_DIR.mkdir(parents=True, exist_ok=True)
        out = open(APP_DIR / "pip.log", "w", encoding="utf-8")
    except OSError:
        import io
        out = io.StringIO()
    sys.stdout = sys.stderr = out
    try:
        # distlib (inside pip) finds its script-launcher templates through the module loader; it does not
        # know PyInstaller's loader, but the files are on disk next to the module, so the plain finder works
        import pip._vendor.distlib as distlib
        from pip._vendor.distlib import resources
        resources.register_finder(distlib.__loader__, resources.ResourceFinder)
        from pip._internal.cli.main import main as pip_main
        return int(pip_main(args) or 0)
    except SystemExit as e:
        return int(e.code or 0)
    finally:
        out.flush()


def main(argv: list[str] | None = None) -> int:
    import argparse
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] == ["--pip"]:
        return _run_bundled_pip(argv[1:])
    if argv[:1] == ["--check-uia"]:      # diagnostics: what the program sees in Claude, and the voice
        _setup_logging()
        try:
            from . import reply_reader
            from .speech import Speaker
            info = reply_reader.diagnose()
            info["voice_" + load_settings().source_lang] = Speaker().has_voice(load_settings().source_lang)
            log.info("check-uia: %s", info)
            print(info)
            return 0 if info.get("claude_window") else 2
        except Exception:
            log.exception("check-uia failed")
            return 1
    if argv[:1] == ["--check-voice"]:      # diagnostics: can the natural voice be made (no sound is played)?
        _setup_logging()
        import os
        import tempfile
        from . import speech
        s = load_settings()
        path = os.path.join(tempfile.gettempdir(), "vt-check-voice.mp3")
        try:
            speech.synthesize("Проверка голоса.", speech.neural_voice(s.source_lang, s.tts_voice)
                              or speech.neural_voice("ru"), 0, path)
            size = os.path.getsize(path)
            log.info("check-voice: %d bytes of audio", size)
            print(f"voice ok: {size} bytes")
            if "--play" in argv:                 # also play it (MCI), as «Читать вслух» does
                import threading
                import time as _t
                t0 = _t.monotonic()
                speech._Mci().play(path, threading.Event())
                log.info("check-voice: played in %.1f s", _t.monotonic() - t0)
                print(f"played in {_t.monotonic() - t0:.1f} s")
            os.remove(path)
            return 0
        except Exception:
            log.exception("check-voice failed")
            return 1
    if argv[:1] == ["--check-offline-engine"]:      # diagnostics: can the installed .exe load faster-whisper?
        _setup_logging()
        from . import whisper_setup
        whisper_setup.add_libs_to_path()
        try:
            import faster_whisper  # noqa: F401
            log.info("offline engine loads: faster_whisper %s", getattr(faster_whisper, "__version__", "?"))
            return 0
        except Exception:
            log.exception("offline engine does not load")
            return 1
    parser = argparse.ArgumentParser(prog="voicetranslate", description="Voice Translate")
    parser.add_argument("--selftest", action="store_true", help="показать значок и окна и закрыться через 2 с")
    parser.add_argument("--create-desktop-shortcut", action="store_true", help="создать ярлык на рабочем столе")
    args = parser.parse_args(argv)
    _setup_logging()

    if args.create_desktop_shortcut:
        try:
            lnk = create_desktop_shortcut()
        except VTError as e:
            print(str(e), file=sys.stderr)
            return 1
        print(f"Ярлык создан: {lnk}")
        return 0

    _enable_dpi_awareness()
    if not args.selftest and not _single_instance():
        _message_box("Voice Translate уже запущен — его значок у часов.")
        return 0
    settings = load_settings()
    if autostart.is_frozen() and not args.selftest:
        from . import __version__
        from .config import after_install
        fresh = after_install(settings, __version__)
        if fresh is not None:
            settings = fresh
            try:
                save_settings(settings)
            except Exception:
                log.exception("settings not saved after install")
    from . import whisper_setup
    whisper_setup.add_libs_to_path()
    if autostart.is_frozen() and settings.autostart and not args.selftest:
        try:   # an older autostart shortcut may still point to the Python version of the program
            autostart.set_autostart(True)
        except VTError:
            log.warning("autostart shortcut not refreshed")
    try:
        app = App(settings)
        if args.selftest:
            code = app.selftest()
            print("selftest ok" if code == 0 else f"selftest failed: {app.errors}")
            return code
        app.run()
    except Exception:
        log.exception("fatal error")
        _message_box(MSG_UNEXPECTED)
        return 1
    return 0
