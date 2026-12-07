"""Read Claude's last reply from the Claude Desktop window, as Markdown.

UI Automation shows each message as an element with the ARIA role "article". Only the structure is used
(names are localised):
- a Claude reply has a content group and a toolbar (Copy, Fork, Read aloud…);
- a reply that is still being written has a content group and no toolbar yet;
- the user's own messages have no content group (their text is a direct child).
Claude Code sessions show the conversation differently: a flat list (ARIA role "feed"); after each finished
Claude reply comes a hidden "show message actions" button (a button with « — » in its name), which turns into
the toolbar with Copy when pressed. The user's own messages keep their actions inside their article.
The reply's own Copy button is pressed (UI Automation Invoke: no mouse, no keys, no focus change):
Claude puts the reply on the clipboard as Markdown, with code in ``` fences. The previous clipboard text
is put back afterwards, pictures and copied files included (clipboard_backup).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

COPY_NAMES = ("копировать", "copy")
STOP_NAMES = ("остановить", "stop", "stop response", "прервать")
COPY_WAIT = 1.5          # seconds to wait for the clipboard to change after Copy

UIA_GROUP = 50026
UIA_TOOLBAR = 50021
UIA_BUTTON = 50000
UIA_EDIT = 50004
UIA_CONTROL_TYPE_PROPERTY = 30003
UIA_INVOKE_PATTERN = 10000
TREE_SCOPE_DESCENDANTS = 4
UIA_SCROLL_PATTERN = 10004
UIA_NO_SCROLL = -1.0
AT_END = 99.0              # scroll percent from which the conversation counts as scrolled to its end
SCROLL_WAIT = 2.0          # seconds to wait for Claude to draw the end of the conversation
FEED_SETTLE = 2.0          # seconds to wait for the Copy button of a reply Claude has just finished

# statuses of ReplyRead; PREVIOUS only from pick_*: Claude is writing a new reply, the one before it is used
PREVIOUS = "previous"
OK, STREAMING, NO_REPLY, NO_CLAUDE, HIDDEN, CLIPBOARD_NOT_TEXT, FAILED = (
    "ok", "streaming", "no_reply", "no_claude", "hidden", "clipboard_not_text", "failed")

MESSAGES = {
    STREAMING: "Claude ещё отвечает — нажмите, когда ответ закончится",
    NO_REPLY: "В открытой сессии Claude нет ответа для перевода",
    NO_CLAUDE: "Claude Desktop не найден",
    HIDDEN: "Окно Claude скрыто или свёрнуто — откройте его и нажмите снова",
    CLIPBOARD_NOT_TEXT: "Буфер обмена занят другой программой или в нём слишком много данных — повторите",
    FAILED: "Не удалось прочитать ответ Claude",
}


@dataclass
class ReplyRead:
    status: str
    text: str = ""
    reply_id: str = ""
    previous: bool = False       # Claude is writing a new reply; this is the one before it
    texts: list[str] = field(default_factory=list)    # several last replies, oldest first; text = the newest
    plain: bool = False          # the newest reply was read from the screen (no Copy button): no bold or links


def pick_reply(articles: list[dict]) -> tuple[str, int | None]:
    """Choose the last finished reply. Each article: {"content": bool, "toolbar": bool}.
    While the newest reply is still being written: (PREVIOUS, the finished reply before it), or (STREAMING, None)
    when there is none. (NO_REPLY, None) when there is no reply at all."""
    replies = [i for i, a in enumerate(articles) if a.get("content")]
    if not replies:
        return NO_REPLY, None
    last = replies[-1]
    if not articles[last].get("toolbar"):
        done = [i for i in replies[:-1] if articles[i].get("toolbar")]
        return (PREVIOUS, done[-1]) if done else (STREAMING, None)
    return OK, last


SCREEN = "screen"     # from pick_feed_actions only: the reply has no Copy button, read its text from the screen


def previous_turn_span(items: list[str]) -> tuple[int, int] | None:
    """(start, end) — the feed items strictly between the user's last two messages: Claude's previous turn.
    None when the user has written no message."""
    users = [i for i, k in enumerate(items) if k == "user"]
    if not users:
        return None
    return (users[-2] if len(users) > 1 else -1), users[-1]


def pick_feed_actions(items: list[str], running: bool) -> tuple[str, int | None]:
    """Claude Code feed, in screen order. Each item: "reply" (a Claude reply), "actions" (a reply's actions:
    the hidden button or its toolbar), "user" (the user's message) or "other". The actions after the last reply
    belong to it. While Claude writes, the reply to translate is the previous turn's: its actions lie between the
    user's last two messages. Some replies have no actions at all — then (SCREEN, None), never an older reply's."""
    replies = [i for i, k in enumerate(items) if k == "reply"]
    actions = [i for i, k in enumerate(items) if k == "actions"]
    if running:
        span = previous_turn_span(items)
        if span is not None:
            start, end = span
            if not any(i > end for i in actions):     # no finished reply in the turn being written
                inside = [i for i in actions if start < i < end]
                if inside:
                    return PREVIOUS, inside[-1]
                if any(start < i < end for i in replies):
                    return SCREEN, None
    if not actions:
        return (STREAMING if running else NO_REPLY), None
    if running or (replies and replies[-1] > actions[-1]):
        return PREVIOUS, actions[-1]     # a new reply is being written: the last finished one is before it
    return OK, actions[-1]


AUTO = 0              # count for read_last_reply: short replies — up to AUTO_MAX of them, a long one — alone
AUTO_MAX = 5
SHORT_CHARS = 350     # a short reply: at most this long and at most SHORT_SENTENCES sentences, no code block
SHORT_SENTENCES = 2


def is_short(text: str) -> bool:
    """A reply of one or two sentences."""
    import re
    t = (text or "").strip()
    if not t or len(t) > SHORT_CHARS or "```" in t:
        return False
    parts = [p for p in re.split(r"(?<=[.!?…])\s+|\n+", t) if re.search(r"[^\W\d_]", p)]
    return len(parts) <= SHORT_SENTENCES


def auto_reads(first: "ReplyRead", read_back, limit: int = AUTO_MAX) -> list["ReplyRead"]:
    """AUTO: the newest reply, and while it and the ones before it are short, the earlier ones too (up to
    `limit` in all). read_back(k) reads the reply k steps before the newest, or None when there is none.
    Oldest first."""
    reads = [first]
    if first.status != OK or not is_short(first.text):
        return reads
    seen = {first.text}
    for back in range(1, limit):
        r = read_back(back)
        if r is None or r.status != OK or not is_short(r.text) or r.text in seen:
            break
        seen.add(r.text)
        reads.insert(0, r)
    return reads


def last_n(indices: list[int], upto: int, count: int) -> list[int]:
    """The last `count` of `indices` that are not after `upto`, oldest first."""
    return [i for i in indices if i <= upto][-max(1, count):]


def is_claude_heading(text: str) -> bool:
    """Whose message a screen-reader heading names: «Ответ Claude: …» / «Claude said: …» — Claude's,
    «Вы сказали: …» / «You said: …» — the user's. An actions button carries the heading after « — »."""
    label = (text or "").split(" — ", 1)[-1].split(":", 1)[0]
    return "claude" in label.lower()


def is_reply_toolbar(names: list[str]) -> bool:
    """A Claude reply's toolbar in Claude Code: «Копировать» comes first (Copy, Fork, Pin, Read aloud).
    The user's message toolbar has Copy last (Fork, Rewind, Edit, Copy); any toolbar without Copy is not ours."""
    return pick_copy_button(names) == 0


def pick_copy_button(names: list[str]) -> int | None:
    """Index of the Copy button among a toolbar's buttons, by its name only. None when there is no such
    button: another button must never be pressed (a toolbar may hold «rate the reply» buttons)."""
    for i, n in enumerate(names):
        if (n or "").strip().lower() in COPY_NAMES:
            return i
    return None


def is_stop_name(name: str) -> bool:
    return (name or "").strip().lower() in STOP_NAMES


# ---------------------------------------------------------------- reading an unfinished reply from the screen (no buttons, no clipboard)
# While Claude is still writing, the text written so far is read straight from the window: element names only,
# nothing is pressed. Formatting is partly lost (bold, code, links come as plain text); lists and headings stay.

_JOIN_AFTER = "([«“\"'/-"
_JOIN_BEFORE = ".,;:!?)]»”\"'…/-%"
_SENTENCE_END = ".!?:…"           # a piece ending like this ends its paragraph
_CLOSING = "»”\"')]*`"


def join_runs(runs: list[str]) -> list[str]:
    """Text pieces of one prose block into paragraphs. Bold or code inside a sentence comes as a separate
    piece («map. » + «Bold word» + « here»): a piece is glued to the previous one when they meet at a space
    or punctuation; otherwise it starts a new paragraph."""
    paras: list[str] = []
    for run in runs:
        if not run or not run.strip():
            if paras and run:
                paras[-1] += run
            continue
        if paras and (paras[-1][-1:].isspace() or run[:1].isspace() or run[:1] in _JOIN_BEFORE
                      or paras[-1][-1:] in _JOIN_AFTER):
            paras[-1] += run
        elif paras and paras[-1].rstrip().rstrip(_CLOSING)[-1:] not in _SENTENCE_END:
            paras[-1] += " " + run        # a quoted or bold word inside a sentence: «The private» + «Оплаты»
        else:
            paras.append(run)
    return [p.strip() for p in paras if p.strip()]


def blocks_to_markdown(blocks: list[tuple[str, object]]) -> str:
    """[(kind, value)] in screen order -> Markdown. kinds: "runs" (list of text pieces), "li" (list item text),
    "h" (heading), "table" (list of rows), "p" (a ready paragraph)."""
    out: list[str] = []
    prev = ""
    for kind, value in blocks:
        if kind == "runs":
            for p in join_runs(list(value)):
                out.append(p)
        elif kind == "li":
            text = str(value).strip()
            if text:
                if prev == "li":
                    out[-1] += "\n- " + text
                else:
                    out.append("- " + text)
        elif kind == "h":
            if str(value).strip():
                out.append("## " + str(value).strip())
        elif kind == "table":
            rows = [list(r) for r in value if r]
            if rows:
                cols = max(len(r) for r in rows)
                rows = [r + [""] * (cols - len(r)) for r in rows]
                lines = ["| " + " | ".join(c.replace("|", "/") for c in rows[0]) + " |",
                         "|" + "---|" * cols]
                lines += ["| " + " | ".join(c.replace("|", "/") for c in r) + " |" for r in rows[1:]]
                out.append("\n".join(lines))
        elif kind == "p":
            if str(value).strip():
                out.append(str(value).strip())
        prev = kind
    return "\n\n".join(out)


@dataclass
class UnfinishedRead:
    running: bool             # Claude is writing right now (or waits for an answer to its question card)
    text: str = ""            # Markdown of the current turn's text so far ("" when nothing yet)
    status: str = OK          # NO_CLAUDE / HIDDEN / FAILED when nothing could be read
    question: bool = False    # the turn ends with a question card (Claude asks, offers options, waits)


# Claude Code question card: a group with this class inside the feed; its text pieces are the question,
# its option buttons hold the option title and its explanation as text pieces.
CARD_CLASS = "epitaxy-approval-card"
OPTION_CLASS = "epitaxy-answer-option"


def card_markdown(question: list[str], options: list[tuple[str, str]]) -> str:
    """A question card as Markdown: the question, then each option as «- **title** — explanation»."""
    parts = join_runs(question)
    items = []
    for title, note in options:
        title, note = (title or "").strip(), (note or "").strip()
        if title:
            items.append(f"- **{title}** — {note}" if note else f"- **{title}**")
        elif note:
            items.append(f"- {note}")
    if items:
        parts.append("\n".join(items))
    return "\n\n".join(parts)


def _classes(el) -> list[str]:
    return (el.CurrentClassName or "").split()


def _card_text(s, card) -> str:
    question: list[str] = []
    options: list[tuple[str, str]] = []
    for k in s.children(card):
        role = (k.CurrentAriaRole or "")
        if k.CurrentControlType == UIA_BUTTON:
            if OPTION_CLASS not in _classes(k):
                continue                  # «Другое», «Пропустить», «Отправить» — Claude's own interface words
            pieces = [(d.CurrentName or "").strip() for d in s.children(k)
                      if (d.CurrentAriaRole or "") == "description"]
            pieces = [p for p in pieces if p]
            if pieces:
                options.append((pieces[0], " ".join(pieces[1:])))
            else:
                options.append(((k.CurrentName or "").strip(), ""))
        elif role == "description":
            question.append(k.CurrentName or "")
        elif role == "code":
            question.append(f"`{_text_of(s, k)}`")
        elif k.CurrentControlType == UIA_GROUP:
            text = _text_of(s, k)
            if text:
                question.append(text)
    return card_markdown(question, options)


_CONTENT_ROLES = ("description", "list", "heading", "table", "code", "blockquote", "paragraph")


def _is_prose_box(s, el) -> bool:
    """A box with text Claude wrote: a group without a CSS class holding text pieces, lists, headings.
    Tool rows, the plan list, buttons and status lines all have classes."""
    try:
        if el.CurrentControlType != UIA_GROUP or (el.CurrentClassName or "") != "":
            return False
        return any((k.CurrentAriaRole or "") in _CONTENT_ROLES for k in s.children(el))
    except Exception:
        return False


def _text_of(s, el) -> str:
    name = (el.CurrentName or "").strip()
    if name:
        return name
    return " ".join(t for t in (_text_of(s, k) for k in s.children(el)) if t)


def _box_blocks(s, box) -> list[tuple[str, object]]:
    blocks: list[tuple[str, object]] = []
    runs: list[str] = []

    def flush():
        if runs:
            blocks.append(("runs", list(runs)))
            runs.clear()

    for k in s.children(box):
        role = (k.CurrentAriaRole or "")
        if role == "description":
            runs.append(k.CurrentName or "")
            continue
        if role == "code":
            code = _text_of(s, k)
            if "\n" not in code:          # inline code inside a sentence
                runs.append(f"`{code}`" if code else "")
                continue
            flush()
            blocks.append(("p", f"```\n{code}\n```"))
            continue
        flush()
        if role == "list":
            for li in s.children(k):
                blocks.append(("li", li.CurrentName or _text_of(s, li)))
        elif role == "heading":
            blocks.append(("h", _text_of(s, k)))
        elif role == "table":
            rows = []
            for row in s.children(k):
                cells = [_text_of(s, c) for c in s.children(row)]
                if any(cells):
                    rows.append(cells)
            blocks.append(("table", rows))
        else:
            blocks.append(("p", _text_of(s, k)))
    flush()
    return blocks


def _prose_in(s, el, depth: int = 0) -> list[tuple[str, object]]:
    """Blocks of every prose box inside `el`, in screen order."""
    if depth > 12:
        return []
    try:
        if CARD_CLASS in _classes(el):
            text = _card_text(s, el)
            return [("p", text)] if text.strip() else []
    except Exception:
        pass
    if _is_prose_box(s, el):
        return _box_blocks(s, el)
    out: list[tuple[str, object]] = []
    try:
        for k in s.children(el):
            out += _prose_in(s, k, depth + 1)
    except Exception:
        pass
    return out


def read_unfinished() -> UnfinishedRead:
    """Text of the current turn so far, read from the window without pressing anything. Never raises."""
    hwnd = _claude_hwnd()
    if not hwnd:
        return UnfinishedRead(False, status=NO_CLAUDE)
    try:
        with _Session() as s:
            root = s.uia.ElementFromHandle(hwnd)
            running = s.stop_button_visible(root)
            if not running:               # nothing being written: the finished reply is read the usual way
                return UnfinishedRead(False)
            # an open question card keeps the Stop button visible; an answered card leaves the window
            question = s.question_card(root) is not None
            saved = s.scroll_to_end(root)
            try:
                return UnfinishedRead(True, _turn_text(s, root), question=question)
            finally:
                s.restore_scroll(saved)
    except Exception:
        log.exception("reading the unfinished reply failed")
        return UnfinishedRead(False, status=FAILED)


def _turn_text(s, root) -> str:
    """Markdown of the text Claude has written so far in the current turn."""
    feed = s.feed(root)
    blocks: list[tuple[str, object]] = []
    if feed is not None:          # Claude Code session: everything after the user's last message
        items = s.children(feed)
        start = 0
        for i, el in enumerate(items):
            try:
                if (el.CurrentAriaRole or "") == "article" and not s.is_reply_article(s.children(el)):
                    start = i + 1
            except Exception:
                continue
        return _span_text(s, items[start:])
    else:                         # chat: the reply that is still being written
        arts = s.articles(root)
        if arts and arts[-1][1]["content"]:
            blocks = _prose_in(s, arts[-1][0])
            if not blocks:        # chat replies may hold their text in classed boxes
                blocks = [("p", _text_of(s, k)) for k in s.children(arts[-1][0])
                          if k.CurrentControlType != UIA_TOOLBAR]
    return blocks_to_markdown(blocks)


def _span_text(s, elements) -> str:
    """Markdown of the text Claude wrote in these feed items (screen order)."""
    blocks: list[tuple[str, object]] = []
    for el in elements:
        try:
            if (el.CurrentAriaRole or "") == "description":    # a short note Claude wrote between steps
                blocks.append(("p", el.CurrentName or ""))
            else:
                blocks += _prose_in(s, el)
        except Exception:
            continue
    return blocks_to_markdown(blocks)


# ---------------------------------------------------------------- UI Automation (Windows only)

class _Session:
    """COM + UIAutomation for one call on the current thread."""

    def __enter__(self):
        import comtypes
        import comtypes.client
        try:
            comtypes.CoInitializeEx(comtypes.COINIT_MULTITHREADED)
            self._init = True
        except OSError:
            self._init = False
        comtypes.client.GetModule("UIAutomationCore.dll")
        from comtypes.gen import UIAutomationClient as uia_mod
        self.mod = uia_mod
        self.uia = comtypes.client.CreateObject(uia_mod.CUIAutomation, interface=uia_mod.IUIAutomation)
        self.walker = self.uia.ControlViewWalker
        return self

    def __exit__(self, *exc):
        self.uia = self.walker = None
        if self._init:
            import comtypes
            try:
                comtypes.CoUninitialize()
            except Exception:
                pass
        return False

    def children(self, el) -> list:
        out = []
        ch = self.walker.GetFirstChildElement(el)
        while ch:
            out.append(ch)
            ch = self.walker.GetNextSiblingElement(ch)
        return out

    def articles(self, root) -> list[tuple[object, dict, object | None]]:
        """[(element, {"content", "toolbar"}, toolbar element)] for every message, in screen order."""
        found = root.FindAll(TREE_SCOPE_DESCENDANTS,
                             self.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_GROUP))
        out = []
        for i in range(found.Length):
            el = found.GetElement(i)
            try:
                if (el.CurrentAriaRole or "") != "article":
                    continue
                kids = self.children(el)
                toolbar = next((k for k in kids if k.CurrentControlType == UIA_TOOLBAR), None)
                content = self.is_reply_article(kids)
                out.append((el, {"content": content, "toolbar": toolbar is not None}, toolbar))
            except Exception:
                continue
        return out

    @staticmethod
    def is_reply_article(kids) -> bool:
        """A message (article) written by Claude: by its screen-reader heading («Ответ Claude: …»);
        without a heading — by its content group (the user's own messages have their text directly)."""
        heading = next((k.CurrentName for k in kids if (k.CurrentAriaRole or "") == "heading"), "")
        if heading:
            return is_claude_heading(heading)
        return any(k.CurrentControlType == UIA_GROUP for k in kids)

    @staticmethod
    def is_user_article(kids) -> bool:
        """The user's own message: its screen-reader heading names the user («Вы сказали: …»). Messages without
        a heading (the reply being written, «context cleared») are neither."""
        heading = next((k.CurrentName for k in kids if (k.CurrentAriaRole or "") == "heading"), "")
        return bool(heading) and not is_claude_heading(heading)

    def feed(self, root):
        found = root.FindAll(TREE_SCOPE_DESCENDANTS,
                             self.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_GROUP))
        for i in range(found.Length):
            el = found.GetElement(i)
            try:
                if (el.CurrentAriaRole or "") == "feed":
                    return el
            except Exception:
                continue
        return None

    def question_card(self, root):
        """The question card Claude shows in a Claude Code session while it waits for an answer, or None."""
        feed = self.feed(root)
        if feed is None:
            return None
        found = feed.FindAll(TREE_SCOPE_DESCENDANTS,
                             self.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_GROUP))
        for i in range(found.Length - 1, -1, -1):
            el = found.GetElement(i)
            try:
                if CARD_CLASS in _classes(el):
                    return el
            except Exception:
                continue
        return None

    def feed_items(self, feed) -> list[tuple[object, str]]:
        """[(element, kind)] of the Claude Code feed, see pick_feed_actions."""
        out = []
        for el in self.children(feed):
            kind = "other"
            try:
                ct = el.CurrentControlType
                if ct == UIA_TOOLBAR:
                    if self.reply_toolbar(el):
                        kind = "actions"
                elif self._is_reveal_button(el):
                    kind = "actions"
                elif (el.CurrentAriaRole or "") == "article":
                    kids = self.children(el)
                    if self.is_reply_article(kids):
                        kind = "reply"
                    elif self.is_user_article(kids):
                        kind = "user"
                elif ct == UIA_GROUP:
                    # the newest reply keeps its actions (toolbar or the hidden button) inside a wrapper group
                    found = self._loose_actions(el)
                    if found is not None:
                        el, kind = found, "actions"
            except Exception:
                pass
            out.append((el, kind))
        return out

    def reply_toolbar(self, toolbar) -> bool:
        buttons = toolbar.FindAll(TREE_SCOPE_DESCENDANTS,
                                  self.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_BUTTON))
        return is_reply_toolbar([buttons.GetElement(i).CurrentName or "" for i in range(buttons.Length)])

    @staticmethod
    def _is_reveal_button(el) -> bool:
        """The hidden «Show message actions — Ответ Claude: …» button of a Claude reply."""
        return el.CurrentControlType == UIA_BUTTON and " — " in (el.CurrentName or "") \
            and (el.CurrentClassName or "").split() == ["sr-only"] and is_claude_heading(el.CurrentName)

    def _inside_message(self, el, group) -> bool:
        cmp = self.uia.CompareElements
        p = self.walker.GetParentElement(el)
        while p and not cmp(p, group):
            if (p.CurrentAriaRole or "") == "article":
                return True
            p = self.walker.GetParentElement(p)
        return False

    def _loose_actions(self, group):
        """A reply's actions inside the group and not inside a message (article): its toolbar, else its
        hidden button. The user's messages keep their own actions inside their article."""
        cond = self.uia.CreatePropertyCondition
        toolbars = group.FindAll(TREE_SCOPE_DESCENDANTS, cond(UIA_CONTROL_TYPE_PROPERTY, UIA_TOOLBAR))
        for i in range(toolbars.Length):
            tb = toolbars.GetElement(i)
            if not self._inside_message(tb, group) and self.reply_toolbar(tb):
                return tb
        buttons = group.FindAll(TREE_SCOPE_DESCENDANTS, cond(UIA_CONTROL_TYPE_PROPERTY, UIA_BUTTON))
        for i in range(buttons.Length):
            b = buttons.GetElement(i)
            if self._is_reveal_button(b) and not self._inside_message(b, group):
                return b
        return None

    def content_visible(self, root) -> bool:
        """A hidden or fully covered Claude window shows only its frame (about a dozen elements):
        no message box, no messages."""
        edits = root.FindAll(TREE_SCOPE_DESCENDANTS,
                             self.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_EDIT))
        return any("ProseMirror" in (edits.GetElement(i).CurrentClassName or "") for i in range(edits.Length))

    def scroller(self, el):
        """The scroll pattern of the conversation that holds `el` (the nearest scrollable parent), or None."""
        p = el
        while p:
            try:
                pat = p.GetCurrentPattern(UIA_SCROLL_PATTERN)
                if pat:
                    sp = pat.QueryInterface(self.mod.IUIAutomationScrollPattern)
                    if sp.CurrentVerticallyScrollable:
                        return sp
            except Exception:
                pass
            p = self.walker.GetParentElement(p)
        return None

    def conversation_anchor(self, root):
        feed = self.feed(root)
        if feed is not None:
            return feed
        arts = self.articles(root)
        return arts[-1][0] if arts else None

    def scroll_to_end(self, root) -> tuple[object, float] | None:
        """Claude draws only the part of a long conversation near the view: scrolled up, the newest replies
        are missing from the window. Scroll the conversation to its end (UI Automation scroll, no mouse,
        no keys, nothing pressed) and wait until it is drawn. Returns (scroller, previous position) for
        restore_scroll, or None when it already was at the end."""
        anchor = self.conversation_anchor(root)
        sp = self.scroller(anchor) if anchor is not None else None
        if sp is None:
            return None
        before = sp.CurrentVerticalScrollPercent
        if before < 0 or before >= AT_END:
            return None
        log.info("conversation scrolled up (%.0f%%): scrolling to the end to read", before)
        sp.SetScrollPercent(UIA_NO_SCROLL, 100.0)
        deadline = time.monotonic() + SCROLL_WAIT
        last = None
        while time.monotonic() < deadline:
            time.sleep(0.15)
            try:
                anchor = self.conversation_anchor(root)
                sp2 = self.scroller(anchor) if anchor is not None else None
                if sp2 is not None and sp2.CurrentVerticalScrollPercent < AT_END:
                    sp2.SetScrollPercent(UIA_NO_SCROLL, 100.0)     # the conversation grew while being drawn
                    continue
                size = len(self.children(anchor)) if anchor is not None else 0
            except Exception:
                continue
            if size == last:
                break
            last = size
        return sp, before

    @staticmethod
    def restore_scroll(saved) -> None:
        if not saved:
            return
        sp, before = saved
        try:
            sp.SetScrollPercent(UIA_NO_SCROLL, before)
        except Exception:
            log.info("scroll position not restored")

    def stop_button_visible(self, root) -> bool:
        found = root.FindAll(TREE_SCOPE_DESCENDANTS,
                             self.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_BUTTON))
        for i in range(found.Length):
            b = found.GetElement(i)
            try:
                if is_stop_name(b.CurrentName) and not b.CurrentIsOffscreen:
                    return True
            except Exception:
                continue
        return False


def _claude_hwnd() -> int | None:
    from .insert import find_claude_window
    return find_claude_window()


def turn_state() -> tuple[bool, str]:
    """(Claude is writing a reply right now, id of the last finished reply). Never raises."""
    hwnd = _claude_hwnd()
    if not hwnd:
        return False, ""
    try:
        with _Session() as s:
            root = s.uia.ElementFromHandle(hwnd)
            running = s.stop_button_visible(root)
            rid = ""
            feed = s.feed(root)
            if feed is not None:          # Claude Code session (see _read_last_reply)
                kinds = [k for _e, k in s.feed_items(feed)]
                st, i = pick_feed_actions(kinds, running)
                if i is not None:
                    rid = f"feed|{kinds.count('reply')}|{i}"
                return running, rid
            arts = s.articles(root)
            status, idx = pick_reply([a[1] for a in arts])
            if idx is not None and status in (OK, PREVIOUS):
                rid = f"{arts[idx][0].CurrentName}|{len(arts)}"
            elif status == STREAMING:
                running = True
            return running, rid
    except Exception:
        log.exception("reading Claude turn state failed")
        return False, ""


def read_last_reply(count: int = 1) -> ReplyRead:
    """The last finished Claude reply as Markdown (via its Copy button); with count > 1 also the ones before it
    (ReplyRead.texts, oldest first; fewer when fewer are on screen). Never raises."""
    hwnd = _claude_hwnd()
    if not hwnd:
        return ReplyRead(NO_CLAUDE)
    try:
        with _Session() as s:
            root = s.uia.ElementFromHandle(hwnd)
            saved = s.scroll_to_end(root)
            try:
                return _read_last_reply(s, root, count)
            finally:
                s.restore_scroll(saved)
    except Exception:
        log.exception("reading Claude reply failed")
        return ReplyRead(FAILED)


def _read_last_reply(s, root, count: int) -> ReplyRead:
    # a Claude Code session is always read as a feed: some of its replies keep their toolbar inside the message,
    # like in a chat, and the chat rules would then take such an older reply instead of the newest one
    feed = s.feed(root)
    if feed is not None:
        return _read_from_feed(s, root, feed, count)
    arts = s.articles(root)
    status, idx = pick_reply([a[1] for a in arts])
    if idx is None:
        if status == NO_REPLY and not s.content_visible(root):
            return ReplyRead(HIDDEN)
        return ReplyRead(status)
    finished = [i for i, a in enumerate(arts) if a[1]["content"] and a[1]["toolbar"]]

    def read(i):
        el, _info, toolbar = arts[i]
        return _copy_from_toolbar(s, toolbar, f"{el.CurrentName}|{len(arts)}", previous=status == PREVIOUS)

    if count == AUTO:
        pos = finished.index(idx)
        return _combine(auto_reads(read(idx), lambda k: read(finished[pos - k]) if pos - k >= 0 else None))
    return _combine([read(i) for i in last_n(finished, idx, count)])


def _combine(reads: list[ReplyRead]) -> ReplyRead:
    """Several reads (oldest first) into one: an older reply that failed is skipped, the newest decides."""
    last = reads[-1]
    if last.status != OK:
        return last
    texts = [r.text for r in reads if r.status == OK]
    return ReplyRead(OK, last.text, last.reply_id, last.previous, texts, last.plain)


def newest_reply_without_actions(kinds: list[str]) -> bool:
    """The newest Claude reply in the feed has no actions (no Copy button) yet. Claude Code adds the actions
    of a just finished reply a moment later; until then the reply before it would be taken by mistake."""
    replies = [i for i, k in enumerate(kinds) if k == "reply"]
    actions = [i for i, k in enumerate(kinds) if k == "actions"]
    return bool(replies) and (not actions or replies[-1] > actions[-1])


def _read_from_feed(s, root, feed, count: int = 1) -> ReplyRead:
    """Claude Code session: open the replies' actions (if hidden) and press their Copy. When Claude has finished
    but its newest reply has no Copy button (yet), wait FEED_SETTLE for it, then read that reply from the screen
    instead of taking the one before it."""
    running = s.stop_button_visible(root)
    items = s.feed_items(feed)
    kinds = [k for _e, k in items]
    if not running and newest_reply_without_actions(kinds):
        deadline = time.monotonic() + FEED_SETTLE
        while time.monotonic() < deadline and newest_reply_without_actions(kinds):
            time.sleep(0.25)
            items = s.feed_items(feed)
            kinds = [k for _e, k in items]
        log.info("feed read: newest reply without actions after waiting: %s; items: %s",
                 newest_reply_without_actions(kinds), " ".join(k[0] for k in kinds))   # r=reply a=actions o=other
    status, idx = pick_feed_actions(kinds, running)
    if status == SCREEN:
        # the previous turn's reply has no Copy button: read it from the screen, never take an older reply
        start, end = previous_turn_span(kinds)
        # from the turn's first reply on: before it are status rows and the feed's screen-reader hint
        first = next((i for i in range(start + 1, end) if kinds[i] == "reply"), start + 1)
        text = _span_text(s, s.children(feed)[first:end])
        log.info("feed read: previous reply without actions, read from the screen (%d characters); items: %s",
                 len(text), " ".join(k[0] for k in kinds))
        if text.strip():
            screen = ReplyRead(OK, text, f"screen|{kinds.count('reply')}|{len(text)}", previous=True,
                               texts=[text], plain=True)
            if count != AUTO:
                return screen
            older = [i for i, k in enumerate(kinds) if k == "actions" and i < start]
            base = len(older) - 1          # ordinal (among all actions) of the newest reply before this turn
            return _combine(auto_reads(screen, lambda k: _copy_nth(s, feed, base - k + 1, "feed|older", True)))
        return ReplyRead(STREAMING)
    if not running and newest_reply_without_actions(kinds):
        text = _turn_text(s, root)
        if text.strip():
            screen = ReplyRead(OK, text, f"screen|{kinds.count('reply')}|{len(text)}", plain=True)
            if count == AUTO:
                if idx is None:
                    return _combine([screen])
                base = [i for i, k in enumerate(kinds) if k == "actions"].index(idx)
                return _combine(auto_reads(screen, lambda k: _copy_nth(s, feed, base - k + 1, "feed|older", False)))
            older = _copy_feed(s, feed, items, kinds, idx, count - 1, "feed|older", False)                 if count > 1 and idx is not None else []
            return _combine(older + [screen])
    if idx is None:
        log.info("feed read: %s; items: %s", status, " ".join(k[0] for k in kinds))
        return ReplyRead(status)
    previous = status == PREVIOUS
    rid = f"feed|{kinds.count('reply')}|{(items[idx][0].CurrentName or '')[:80]}"
    if count == AUTO:
        o = [i for i, k in enumerate(kinds) if k == "actions"].index(idx)
        first = _copy_nth(s, feed, o, rid, previous)
        return _combine(auto_reads(first, lambda k: _copy_nth(s, feed, o - k, "feed|older", previous)))
    return _combine(_copy_feed(s, feed, items, kinds, idx, count, rid, previous))


def _copy_nth(s, feed, ordinal: int, rid: str, previous: bool) -> ReplyRead | None:
    """Press Copy of the `ordinal`-th reply actions in the feed; None when there is no such reply."""
    if ordinal < 0:
        return None
    toolbar = _open_actions(s, feed, ordinal)
    if toolbar is None:
        return ReplyRead(FAILED)
    return _copy_from_toolbar(s, toolbar, rid, previous)


def _copy_feed(s, feed, items, kinds, idx, count: int, rid: str, previous: bool) -> list[ReplyRead]:
    """Press Copy of the last `count` replies up to the actions at `idx`, oldest first."""
    actions = [i for i, k in enumerate(kinds) if k == "actions"]
    # by ordinal among the reply actions: opening one toolbar can shift the positions of the others
    ordinals = [actions.index(p) for p in last_n(actions, idx, count)]
    reads, seen = [], set()
    for o in ordinals:
        toolbar = _open_actions(s, feed, o)
        if toolbar is None:
            reads.append(ReplyRead(FAILED))
            continue
        r = _copy_from_toolbar(s, toolbar, rid, previous)
        if r.status == OK and r.text in seen:
            log.info("feed read: the same reply copied twice, skipped")
            continue
        seen.add(r.text)
        reads.append(r)
    return reads


def _nth_actions(s, feed, ordinal: int):
    acts = [el for el, k in s.feed_items(feed) if k == "actions"]
    return acts[ordinal] if 0 <= ordinal < len(acts) else None


def _open_actions(s, feed, ordinal: int):
    """The toolbar of the `ordinal`-th reply actions: pressed open first when it is still the hidden button."""
    el = _nth_actions(s, feed, ordinal)
    if el is None:
        return None
    if el.CurrentControlType == UIA_TOOLBAR:
        return el
    el.GetCurrentPattern(UIA_INVOKE_PATTERN).QueryInterface(s.mod.IUIAutomationInvokePattern).Invoke()
    deadline = time.monotonic() + 1.5
    while time.monotonic() < deadline:
        time.sleep(0.1)
        el = _nth_actions(s, feed, ordinal)        # the button turns into the toolbar
        if el is not None and el.CurrentControlType == UIA_TOOLBAR:
            return el
    log.info("feed read: the actions button did not open a toolbar")
    return None


def _copy_from_toolbar(s, toolbar, rid: str, previous: bool = False) -> ReplyRead:
    buttons = toolbar.FindAll(TREE_SCOPE_DESCENDANTS,
                              s.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_BUTTON))
    names = [buttons.GetElement(i).CurrentName or "" for i in range(buttons.Length)]
    bi = pick_copy_button(names)
    if bi is None:
        return ReplyRead(FAILED)
    text = _copy_via(buttons.GetElement(bi), s.mod)
    if text is None:
        return ReplyRead(CLIPBOARD_NOT_TEXT)
    if not text.strip():
        return ReplyRead(FAILED)
    log.info("reply read: %d characters", len(text))
    return ReplyRead(OK, text, rid, previous)


def _copy_via(button, uia_mod) -> str | None:
    """Press Copy, return the copied text and put the previous clipboard content back (text, pictures,
    files — clipboard_backup). None when the clipboard could not be saved (Copy is not pressed then)."""
    from . import clipboard_backup, insert
    saved = clipboard_backup.save_all()
    if saved is None:
        return None
    before = _clipboard_seq()
    pattern = button.GetCurrentPattern(UIA_INVOKE_PATTERN).QueryInterface(uia_mod.IUIAutomationInvokePattern)
    pattern.Invoke()
    deadline = time.monotonic() + COPY_WAIT
    while time.monotonic() < deadline and _clipboard_seq() == before:
        time.sleep(0.05)
    time.sleep(0.05)
    copied = insert.get_clipboard_text() or ""
    if _clipboard_seq() != before and insert.get_clipboard_text() == copied:   # Claude's copy is still there
        try:
            if not clipboard_backup.restore_all(saved):
                log.warning("previous clipboard content not restored")
        except Exception:
            log.exception("previous clipboard content not restored")
    return copied


def _clipboard_seq() -> int:
    import ctypes
    return int(ctypes.windll.user32.GetClipboardSequenceNumber())


def diagnose() -> dict:
    """For --check-uia: what the program sees in the Claude window (no clicks)."""
    info: dict = {"claude_window": False}
    hwnd = _claude_hwnd()
    if not hwnd:
        return info
    info["claude_window"] = True
    with _Session() as s:
        root = s.uia.ElementFromHandle(hwnd)
        arts = s.articles(root)
        info["messages"] = len(arts)
        info["reply_status"] = pick_reply([a[1] for a in arts])[0]
        edits = root.FindAll(TREE_SCOPE_DESCENDANTS, s.uia.CreatePropertyCondition(UIA_CONTROL_TYPE_PROPERTY, UIA_EDIT))
        info["prompt_box"] = any("ProseMirror" in (edits.GetElement(i).CurrentClassName or "")
                                 for i in range(edits.Length))
        info["claude_writing"] = s.stop_button_visible(root)
    return info
