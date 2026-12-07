"""Translate a Claude reply (Markdown) back into the user's language without touching code.

- fenced code blocks (``` or ~~~) are never sent to the translator;
- inline `code` is replaced by [[N]] markers and put back afterwards; if a marker gets lost,
  that line is translated again with the code left in place;
- Markdown formatting (**bold**, *italic*, [links](url), lists, quotes, tables) is sent as is: Google keeps it;
  link addresses are replaced by markers like code; a line whose formatting marks come back broken
  (other translators) is fixed or, failing that, translated again without them;
- lines without letters (table separators, ---) are not sent at all;
- lines are sent in batches of up to CHUNK characters joined by "\\n", so paragraphs, list markers
  and headings keep their places and long replies need few requests.
"""

from __future__ import annotations

import re
from typing import Callable

CHUNK = 1500
FENCE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE = re.compile(r"`[^`\n]+`")
MARKER = re.compile(r"\[\[(\d+)\]\]")
EMPHASIS = re.compile(r"(\*\*|__)(.+?)\1")
LINK_URL = re.compile(r"\]\(([^)\s]+)\)")
LETTER = re.compile(r"[^\W\d_]")
LINE_PREFIX = re.compile(r"^\s*(?:(?:[-*+]|\d{1,3}[.)]|#{1,6}|>)\s+)+")
SPACED_BOLD =re.compile(r"\*\*\s+(.+?)\s+\*\*")

TranslateFn = Callable[[str], str]


def split_blocks(md: str) -> list[tuple[str, str]]:
    """[(kind, text)] with kind "code" for fenced blocks (fences included) and "text" for the rest."""
    blocks: list[tuple[str, str]] = []
    buf: list[str] = []
    fence: str | None = None
    for line in md.split("\n"):
        m = FENCE.match(line)
        if fence is None and m:
            if buf:
                blocks.append(("text", "\n".join(buf)))
                buf = []
            fence = m.group(1)
            buf.append(line)
        elif fence is not None:
            buf.append(line)
            if line.strip().startswith(fence) and len(buf) > 1:
                blocks.append(("code", "\n".join(buf)))
                buf, fence = [], None
        else:
            buf.append(line)
    if buf:
        blocks.append(("code" if fence else "text", "\n".join(buf)))
    return blocks


def strip_emphasis(line: str) -> str:
    return EMPHASIS.sub(r"\2", line)


def protect_inline(line: str, codes: list[str]) -> str:
    """Replace `code` spans and link addresses by [[N]] markers; N indexes into `codes` (shared across the reply)."""
    def sub(m: re.Match) -> str:
        codes.append(m.group(0))
        return f"[[{len(codes) - 1}]]"

    def sub_url(m: re.Match) -> str:
        codes.append(m.group(0))
        return f"[[{len(codes) - 1}]]"
    return LINK_URL.sub(sub_url, INLINE_CODE.sub(sub, line))


def fix_marks(src: str, done: str) -> str | None:
    """The translated line with its bold marks repaired, or None when they cannot be trusted."""
    done = SPACED_BOLD.sub(r"**\1**", done)
    if done.count("**") != src.count("**") or done.count("**") % 2:
        return None
    return done


def restore_inline(line: str, codes: list[str]) -> str:
    return MARKER.sub(lambda m: codes[int(m.group(1))] if int(m.group(1)) < len(codes) else m.group(0), line)


def markers_in(line: str) -> list[str]:
    return sorted(MARKER.findall(line))


def batch_lines(lines: list[str], limit: int = CHUNK) -> list[list[int]]:
    """Group indexes of non-empty lines into batches whose joined length stays within `limit`
    (a single longer line gets a batch of its own)."""
    batches: list[list[int]] = []
    cur: list[int] = []
    size = 0
    for i, line in enumerate(lines):
        if not line.strip() or not LETTER.search(MARKER.sub("", line)):
            continue                      # empty, or nothing to translate (| --- |, ---, [[0]])
        extra = len(line) + (1 if cur else 0)
        if cur and size + extra > limit:
            batches.append(cur)
            cur, size = [], 0
            extra = len(line)
        cur.append(i)
        size += extra
    if cur:
        batches.append(cur)
    return batches


def translate_lines(lines: list[str], translate: TranslateFn, limit: int = CHUNK) -> list[str]:
    """Translate lines in batches; empty lines stay; if a batch comes back with a different number of lines,
    its lines are translated one by one."""
    out = list(lines)
    for batch in batch_lines(lines, limit):
        joined = "\n".join(lines[i] for i in batch)
        result = translate(joined).split("\n")
        if len(result) == len(batch):
            for i, r in zip(batch, result):
                out[i] = r
        else:
            for i in batch:
                out[i] = translate(lines[i])
    return out


WORD = re.compile(r"[^\W\d_]{2,}")
SENTENCE_END = re.compile(r"(?<=[.!?…])\s+")
COPIED_RUN = 4          # this many source words in a row, unchanged in the result: that part was not translated
MAX_REDO = 40           # lines translated again per reply, at most


def untranslated(src: str, done: str, run: int = COPIED_RUN) -> bool:
    """The translator sent back part of the line as it was: `run` words in a row of the source appear unchanged.
    Google does this now and then for some sentences of a long request."""
    words = WORD.findall(MARKER.sub(" ", src))
    if len(words) < run:
        return False
    grams = {tuple(words[i:i + run]) for i in range(len(words) - run + 1)}
    out = WORD.findall(MARKER.sub(" ", done))
    return any(tuple(out[i:i + run]) in grams for i in range(len(out) - run + 1))


def translate_by_sentence(line: str, translate: TranslateFn) -> str:
    """The line again, one sentence per request: short requests come back translated."""
    parts = [p for p in SENTENCE_END.split(line.strip()) if p]
    return " ".join(translate(p) if LETTER.search(MARKER.sub("", p)) else p for p in parts)


def translate_markdown(md: str, translate: TranslateFn, limit: int = CHUNK) -> str:
    """Translate a Markdown reply; `translate(text)` translates plain text (may be called several times)."""
    blocks = split_blocks(md.replace("\r\n", "\n"))
    out: list[str] = []
    for kind, text in blocks:
        if kind == "code":
            out.append(text)
            continue
        lines = text.split("\n")
        codes: list[str] = []
        # list marks, heading #, quote > stay out of the translator: it may turn "- " into "– "
        prefixes = [m.group(0) if (m := LINE_PREFIX.match(line)) else "" for line in lines]
        bodies = [line[len(p):] for p, line in zip(prefixes, lines)]
        prepared = [protect_inline(body, codes) for body in bodies]
        translated = translate_lines(prepared, translate, limit)
        redo = 0
        for i, (plain, done) in enumerate(zip(prepared, translated)):
            if done is not plain and redo < MAX_REDO and untranslated(plain, done):
                redo += 1
                translated[i] = translate_by_sentence(plain, translate)
        final = []
        for prefix, src, plain, done in zip(prefixes, bodies, prepared, translated):
            fixed = fix_marks(plain, done) if done is not plain else done
            if markers_in(done) != markers_in(plain) or fixed is None:
                # a marker or a bold mark got lost: translate this line again, code in place, no bold
                final.append(prefix + (translate(strip_emphasis(src)) if LETTER.search(src) else src))
            else:
                final.append(prefix + restore_inline(fixed, codes).strip())
        out.append("\n".join(final))
    return "\n".join(out)


def speakable(md: str) -> str:
    """Text for reading aloud: no code blocks, no Markdown marks."""
    parts = []
    for kind, text in split_blocks(md):
        if kind == "code":
            parts.append("(код пропущен)")
            continue
        for line in text.split("\n"):
            if not LETTER.search(line):
                continue                                   # table separators, ---
            line = re.sub(r"^\s*(#{1,6}\s+|[-*+]\s+|\d+[.)]\s+|>\s?)", "", line)
            line = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", line)        # links: their text only
            if line.strip().startswith("|"):
                line = ", ".join(c.strip() for c in line.strip().strip("|").split("|") if c.strip())
            line = INLINE_CODE.sub(lambda m: m.group(0).strip("`"), strip_emphasis(line))
            line = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", line)
            parts.append(line)
    return "\n".join(p for p in parts if p.strip())
