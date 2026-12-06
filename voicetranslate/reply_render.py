"""Markdown of a translated reply -> pieces the translation window draws (no Tk here, tested).

Supported, the way Claude writes: headings, **bold**, *italic*, ***both***, ~~strike~~, `code`, ``` code blocks,
[links](url), bulleted and numbered lists (nested by indentation), > quotes, tables, --- rules.

Items:
- ("text", text, tags, url) — tags: "b", "i", "s", "code", "h1".."h3", "codeblock", "quote", "li0".."li3", "link";
  url is set for link text;
- ("table", rows) — rows of cell texts (formatting marks removed), the first row is the header;
- ("hr",) — a horizontal rule.
"""

from __future__ import annotations

import re

FENCE = re.compile(r"^\s*(```|~~~)")
HEADING = re.compile(r"^\s{0,3}(#{1,6})\s+(.*)$")
RULE = re.compile(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$")
QUOTE = re.compile(r"^\s{0,3}>\s?(.*)$")
LIST = re.compile(r"^(\s*)([-*+]|\d{1,3}[.)])\s+(.*)$")
TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")
INLINE = re.compile(
    r"(?P<code>`[^`\n]+`)"
    r"|\[(?P<ltext>[^\]\n]+)\]\((?P<url>[^)\s]+)\)"
    r"|\*\*\*(?P<bi>.+?)\*\*\*"
    r"|\*\*(?P<b>.+?)\*\*"
    r"|__(?P<b2>.+?)__"
    r"|~~(?P<s>.+?)~~"
    r"|(?<![\w*])\*(?P<i>[^\s*](?:.*?[^\s*])?)\*(?![\w*])"
)
BULLETS = ("•", "◦", "▪", "▪")

Item = tuple


def inline(text: str, tags: tuple[str, ...] = (), url: str | None = None) -> list[Item]:
    """One line's inline formatting -> ("text", ...) items."""
    out: list[Item] = []
    pos = 0
    for m in INLINE.finditer(text):
        if m.start() > pos:
            out.append(("text", text[pos:m.start()], tags, url))
        g = m.groupdict()
        if g["code"]:
            out.append(("text", g["code"][1:-1], tags + ("code",), url))
        elif g["ltext"]:
            out += inline(g["ltext"], tags + ("link",), g["url"])
        elif g["bi"]:
            out += inline(g["bi"], tags + ("b", "i"), url)
        elif g["b"] or g["b2"]:
            out += inline(g["b"] or g["b2"], tags + ("b",), url)
        elif g["s"]:
            out += inline(g["s"], tags + ("s",), url)
        elif g["i"]:
            out += inline(g["i"], tags + ("i",), url)
        pos = m.end()
    if pos < len(text):
        out.append(("text", text[pos:], tags, url))
    return out


def plain(text: str) -> str:
    """Cell text: formatting marks removed, link text kept."""
    return "".join(item[1] for item in inline(text))


def table_cells(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|"):
        s = s[:-1]
    return [plain(c.strip()) for c in s.split("|")]


def render(md: str) -> list[Item]:
    lines = md.replace("\r\n", "\n").split("\n")
    out: list[Item] = []
    i, in_code, blank = 0, False, False

    def newline(tags=()):
        out.append(("text", "\n", tags, None))

    while i < len(lines):
        line = lines[i]
        if FENCE.match(line):
            in_code = not in_code
            i += 1
            continue
        if in_code:
            out.append(("text", line + "\n", ("codeblock",), None))
            i += 1
            continue
        if not line.strip():
            if not blank and out:
                newline()
            blank = True
            i += 1
            continue
        blank = False
        if line.lstrip().startswith("|") and i + 1 < len(lines) and TABLE_SEP.match(lines[i + 1]):
            rows = [table_cells(line)]
            i += 2
            while i < len(lines) and lines[i].lstrip().startswith("|"):
                rows.append(table_cells(lines[i]))
                i += 1
            width = max(len(r) for r in rows)
            out.append(("table", [r + [""] * (width - len(r)) for r in rows]))
            continue
        if RULE.match(line):
            out.append(("hr",))
            i += 1
            continue
        m = HEADING.match(line)
        if m:
            level = min(len(m.group(1)), 3)
            out += inline(m.group(2), (f"h{level}",))
            newline((f"h{level}",))
            i += 1
            continue
        m = QUOTE.match(line)
        if m:
            out += inline(m.group(1), ("quote",))
            newline(("quote",))
            i += 1
            continue
        m = LIST.match(line)
        if m:
            level = min(len(m.group(1).replace("\t", "    ")) // 2, 3)
            mark = m.group(2)
            bullet = BULLETS[level] if mark in "-*+" else mark
            tag = f"li{level}"
            out.append(("text", f"{bullet}\t", (tag,), None))
            out += inline(m.group(3), (tag,))
            newline((tag,))
            i += 1
            continue
        out += inline(line)
        newline()
        i += 1
    while out and out[-1][0] == "text" and out[-1][1] == "\n":
        out.pop()
    return out
