"""Back-translation of Claude replies into the user's language — no Claude tokens, only this program.

Three ways in, one worker:
- translate_last_reply(): the bar button / tray — reads the last finished reply (reply_reader) and translates it;
- translate_clipboard(): the hotkey — translates whatever text the user copied (Ctrl+C) before;
- the auto watcher (setting reply_auto): when Claude finishes a whole turn, translates its last reply.
UI calls go through `post(fn, *args)` (Tk main thread); network and UI Automation run on worker threads.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Callable

from . import reply_reader
from .errors import VTError
from .hotkeys import pretty_hotkey
from .reply_translate import translate_markdown

log = logging.getLogger(__name__)

WATCH_INTERVAL = 1.5       # seconds between looks at the Claude window in auto mode
QUIET_POLLS = 2            # Claude must look idle this many times in a row before the turn counts as finished
MAX_CHARS = 20000          # longer replies are cut (free translators would refuse anyway)

MSG_PREVIOUS = "Claude ещё пишет новый ответ — это перевод предыдущего"
MSG_PLAIN = ("последний ответ прочитан с экрана: у него ещё не было кнопки «Копировать» — без жирного и ссылок; нажмите RU ещё раз через пару секунд для полного вида")
MSG_PLAIN_PREVIOUS = "ответ прочитан с экрана: у него в окне Claude нет кнопки «Копировать» — без жирного и ссылок"
MSG_READING = "Читаю ответ Claude…"
MSG_FEWER = "на экране нашлось ответов: {found} из {asked}"
# titles over each reply when several are translated at once, from the newest back
TITLES = ("Последний ответ", "Предпоследний ответ", "Третий ответ с конца", "Четвёртый ответ с конца",
          "Пятый ответ с конца")
TITLE_LAST_FINISHED = "Последний законченный ответ"


def reply_count(s) -> int:
    """How many last replies the bar button translates (setting reply_count, 1..3); 0 — automatically
    (reply_reader.AUTO: several short replies, a long one alone)."""
    try:
        return max(0, min(3, int(getattr(s, "reply_count", 0))))
    except (TypeError, ValueError):
        return 0


def titled(translations: list[str], previous: bool) -> str:
    """Several translated replies (oldest first) as one Markdown text with a title over each."""
    if len(translations) == 1:
        return translations[0]
    parts = []
    for back, text in zip(range(len(translations) - 1, -1, -1), translations):
        title = TITLE_LAST_FINISHED if back == 0 and previous else TITLES[back]
        parts.append(f"## {title}\n\n{text}")
    return "\n\n".join(parts)


MSG_PARTIAL = ("Claude ещё пишет — переведено то, что уже написано (без жирного и ссылок). "
               "Нажмите RU ещё раз, чтобы дополнить")
MSG_QUESTION = "Claude задаёт вопрос и ждёт ответа — переведены вопрос и варианты ответа"


def split_blocks(markdown: str) -> list[str]:
    return [b for b in (markdown or "").split("\n\n") if b.strip()]


MSG_TRANSLATING = "Перевожу…"
MSG_EMPTY_CLIPBOARD = "В буфере обмена нет текста. Выделите текст, нажмите Ctrl+C, затем {hotkey}"
MSG_BUSY = "Перевод уже идёт — подождите"


class ReplyService:
    def __init__(self, *, get_settings: Callable, post: Callable, window_getter: Callable,
                 make_translator: Callable, get_clipboard: Callable[[], str | None],
                 reader=reply_reader):
        self.get_settings = get_settings
        self.post = post
        self.window = window_getter          # -> ReplyWindow (created lazily on the main thread)
        self.make_translator = make_translator
        self.get_clipboard = get_clipboard
        self.reader = reader
        self._busy = threading.Lock()
        self._watch_stop: threading.Event | None = None
        self._watch_thread: threading.Thread | None = None
        self._partial_cache: dict[tuple[str, str, str], str] = {}   # paragraphs already translated

    # --- entry points (any thread) ---
    def translate_last_reply(self, auto: bool = False) -> None:
        self._start(lambda: self._last_reply_job(auto))

    def translate_clipboard(self) -> None:
        self._start(self._clipboard_job)

    def _start(self, job: Callable[[], None]) -> None:
        if not self._busy.acquire(blocking=False):
            self.post(lambda: self.window().show_message(MSG_BUSY))
            return

        def run():
            try:
                job()
            except Exception:
                log.exception("reply translation failed")
                self._show_error("Не удалось перевести ответ — подробности в журнале программы")
            finally:
                self._busy.release()
        threading.Thread(target=run, name="reply-translate", daemon=True).start()

    # --- jobs (worker thread) ---
    def _last_reply_job(self, auto: bool) -> None:
        if not auto and self._partial_job():
            return
        self._finished_reply_job(auto)

    def _partial_job(self) -> bool:
        """RU while Claude is still writing: translate what is written so far, read straight from the window
        (nothing is pressed). Each paragraph is translated once; pressing RU again adds the new ones.
        False when Claude is not writing or has written no text yet (then the finished reply is translated)."""
        read_partial = getattr(self.reader, "read_unfinished", None)
        if read_partial is None:
            return False
        part = read_partial()
        if part.status != reply_reader.OK or not part.running or not part.text.strip():
            return False
        s = self.get_settings()
        translator = self.make_translator(s)
        src, dst = s.target_lang, s.source_lang
        self.post(lambda: self.window().show_message(MSG_TRANSLATING))
        out = []
        try:
            for block in split_blocks(part.text[:MAX_CHARS]):
                key = (src, dst, block)
                if key not in self._partial_cache:
                    self._partial_cache[key] = translate_markdown(block, lambda x: translator.translate(x, src, dst))
                out.append(self._partial_cache[key])
        except VTError as e:
            self._show_error(str(e))
            return True
        if len(self._partial_cache) > 400:
            self._partial_cache.clear()
        used = getattr(translator, "last_used", "") or getattr(translator, "name", "")
        note = MSG_QUESTION if getattr(part, "question", False) else MSG_PARTIAL
        footer = " · ".join(x for x in (note, f"Переводчик: {used}" if used else "") if x)
        result = "\n\n".join(out)
        self.post(lambda: self.window().show_translation(result, footer))
        return True

    def _finished_reply_job(self, auto: bool) -> None:
        if not auto:
            self.post(lambda: self.window().show_message(MSG_READING))
        asked = 1 if auto else reply_count(self.get_settings())
        r = self.reader.read_last_reply(asked)
        if r.status != reply_reader.OK:
            if not auto:
                self._show_error(reply_reader.MESSAGES.get(r.status, reply_reader.MESSAGES[reply_reader.FAILED]),
                                 kind="muted" if r.status == reply_reader.STREAMING else "error")
            return
        if r.previous and auto:
            return            # auto mode waits for the new reply itself
        texts = r.texts or [r.text]
        notes = [MSG_PREVIOUS] if r.previous else []
        if getattr(r, "plain", False):
            notes.append(MSG_PLAIN_PREVIOUS if r.previous else MSG_PLAIN)
        if asked and len(texts) < asked:
            notes.append(MSG_FEWER.format(found=len(texts), asked=asked))
        self._translate_and_show(texts, auto, note=" · ".join(notes), previous=r.previous)

    def _clipboard_job(self) -> None:
        text = (self.get_clipboard() or "").strip()
        if not text:
            self._show_error(MSG_EMPTY_CLIPBOARD.format(hotkey=pretty_hotkey(self.get_settings().hotkey_reply)), kind="muted")
            return
        self._translate_and_show([text], auto=False)

    def _translate_and_show(self, texts: list[str], auto: bool, note: str = "", previous: bool = False) -> None:
        """texts: one or several replies, oldest first; several are shown with a title over each."""
        s = self.get_settings()
        if not auto:
            self.post(lambda: self.window().show_message(MSG_TRANSLATING))
        limit = MAX_CHARS // len(texts)
        cut = any(len(t) > limit for t in texts)
        translator = self.make_translator(s)       # a fresh instance: last_used stays per request
        src, dst = s.target_lang, s.source_lang    # the reply is in the language we translate into
        try:
            result = titled([translate_markdown(t[:limit], lambda x: translator.translate(x, src, dst))
                             for t in texts], previous)
        except VTError as e:
            self._show_error(str(e))
            return
        used = getattr(translator, "last_used", "") or getattr(translator, "name", "")
        footer = f"Переводчик: {used}" if used else ""
        if cut:
            footer += f" · показаны первые {limit} символов" + (" каждого ответа" if len(texts) > 1 else "")
        if note:
            footer = f"{note} · {footer}" if footer else note
        speak = bool(getattr(s, "reply_speak_auto", False))

        def show():
            w = self.window()
            w.show_translation(result, footer)
            if speak:
                try:
                    w.speak_now()
                except VTError as e:
                    w.footer.config(text=str(e))
        self.post(show)

    def _show_error(self, text: str, kind: str = "error") -> None:
        self.post(lambda: self.window().show_message(text, kind))

    # --- auto mode ---
    def sync_auto(self) -> None:
        """Start or stop the watcher to match the reply_auto setting."""
        on = bool(getattr(self.get_settings(), "reply_auto", False))
        if on and self._watch_thread is None:
            self._watch_stop = threading.Event()
            self._watch_thread = threading.Thread(target=self._watch, args=(self._watch_stop,),
                                                  name="reply-watch", daemon=True)
            self._watch_thread.start()
        elif not on and self._watch_thread is not None:
            self.stop()

    def stop(self) -> None:
        if self._watch_stop is not None:
            self._watch_stop.set()
        self._watch_thread = self._watch_stop = None

    def _watch(self, stop: threading.Event) -> None:
        watcher = TurnWatcher()
        while not stop.wait(WATCH_INTERVAL):
            try:
                running, rid = self.reader.turn_state()
            except Exception:
                log.exception("turn state failed")
                continue
            if watcher.feed(running, rid):
                self.translate_last_reply(auto=True)


class TurnWatcher:
    """Decides when a whole Claude turn has finished: Claude was seen writing, then looked idle
    QUIET_POLLS times in a row, and the last reply is not the one already translated.
    Replies that existed before the watcher started are never translated."""

    def __init__(self, quiet_polls: int = QUIET_POLLS):
        self.quiet_polls = quiet_polls
        self.started = False
        self.seen_running = False
        self.quiet = 0
        self.done_id = ""

    def feed(self, running: bool, reply_id: str) -> bool:
        if not self.started:
            self.started = True
            self.done_id = reply_id
            self.seen_running = running
            return False
        if running:
            self.seen_running = True
            self.quiet = 0
            return False
        if not self.seen_running:
            return False
        self.quiet += 1
        if self.quiet < self.quiet_polls or not reply_id or reply_id == self.done_id:
            return False
        self.done_id = reply_id
        self.seen_running = False
        self.quiet = 0
        return True
