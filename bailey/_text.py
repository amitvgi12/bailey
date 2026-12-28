"""bailey._text — Confluence storage format to plain text, without silent loss.

An agent acts on this text, so a change of meaning is worse than ugly output:
- Struck-out text is marked ~~like this~~, on every line that it covers.
- Table cells are separated by a tab and keep their column, merged ones too.
  A line break inside a cell becomes <br>.
- Code and preformatted text keep their exact layout.
- Dates, links, mentions, symbols and task states are written out.
- What text cannot show, such as an image, is named in place and reported.

The input comes from whoever can edit the page. The parser never raises on
broken markup, and nesting and merged cells are bounded.
"""
from __future__ import annotations

import html
import re
from collections import Counter
from html.parser import HTMLParser

_CDATA = "<![CDATA["
_ESCAPES = re.compile(r"(?:\\u[0-9a-fA-F]{4})+")    # an emoji, spelled out
_SPACE = re.compile(r"\s+")     # includes the no-break space, which breaks commands
_MAX_DEPTH = 100                # nested elements that need a buffer of their own
_MAX_FILL = 50_000              # cells added for merged cells, on one page

_BLOCKS = {"p", "div", "br", "hr", "blockquote", "ul", "ol", "li", "caption", "ac:task",
           "ac:layout-cell", "h1", "h2", "h3", "h4", "h5", "h6"}
_STRUCK = {"del", "s", "strike"}
_RAW = {"pre", "ac:plain-text-body"}
_CELLS = {"td", "th"}
# Not part of what a reader sees.
_HIDDEN = {"ac:task-id", "ac:task-uuid", "ac:placeholder", "ac:adf-attribute"}
_BUFFERED = _RAW | _CELLS | _HIDDEN | {
    "a", "table", "tr", "ac:structured-macro", "ac:macro", "ac:parameter", "ac:link",
    "ac:image", "ac:task-status", "ac:adf-extension", "ac:adf-content",
    "ac:adf-fallback"}
_MACROS = {"ac:structured-macro", "ac:macro"}
_CALLOUTS = {"info", "note", "tip", "warning"}
_NO_CONTENT = {"toc", "toc-zone", "anchor"}     # nothing is lost without these
_RESOURCES = {      # tag: (what it is, attributes that name it)
    "ri:page": ("page", "ri:content-title"),
    "ri:blog-post": ("blog post", "ri:content-title"),
    "ri:content-entity": ("page", "ri:content-id"),
    "ri:attachment": ("attachment", "ri:filename"),
    "ri:url": ("link", "ri:value"),
    "ri:space": ("space", "ri:space-key"),
    "ri:user": ("user", "ri:account-id", "ri:username", "ri:userkey")}


def storage_to_text(storage: str) -> tuple[str, list[str]]:
    """Return (text, warnings about what the text does not show)."""
    parser = _Converter()
    parser.feed(_escape_cdata(storage))
    parser.close()
    return parser.result()


def _escape_cdata(storage: str) -> str:
    """Turn CDATA sections into escaped text, which HTMLParser does not drop."""
    out, pos = [], 0
    while (start := storage.find(_CDATA, pos)) >= 0:
        end = storage.find("]]>", start)
        if end < 0:
            break
        out += storage[pos:start], html.escape(storage[start + len(_CDATA):end],
                                               quote=False)
        pos = end + len("]]>")
    return "".join(out) + storage[pos:]


def _named(kind: str, value: str) -> str:
    return f"[{kind}: {value}]" if value else f"[{kind}]"


def _emoji(fallback: str) -> str:
    def decode(match):
        units = bytes.fromhex(match.group().replace("\\u", ""))
        return units.decode("utf-16-be", errors="replace")
    return _ESCAPES.sub(decode, fallback)


def _number(value: str | None, default: int, highest: int) -> int:
    try:
        return max(0, min(int(value or default), highest))
    except ValueError:
        return default


class _Buffer:
    """The text of one element, as finished lines plus the line being written."""

    def __init__(self, tag: str = "", attrs: dict | None = None):
        self.tag = tag
        self.attrs = attrs or {}
        self.raw = tag in _RAW
        self.lines: list[str] = []
        self.current: list[str] = []
        self.prefix = ""            # a list or heading mark, waiting for its text
        self.struck = False
        self.before = self.after = ""   # space around the text of a link
        self.target: tuple[str, str] | None = None      # link, image
        self.params: dict[str, str] = {}                # macro
        self.has_body = False                           # macro, extension
        self.cells: list[tuple[str, int, int]] = []     # tr
        self.merged: dict[int, tuple[int, str]] = {}    # table: column -> rows, text

    def write(self, text: str, struck: bool = False) -> None:
        if self.raw:
            self.current.append(text)
            return
        text = _SPACE.sub(" ", text)
        if not self.current:
            if text.startswith(" ") and not self.lines:
                self.before = " "
            text = text.lstrip()
        if not text:
            return
        if not self.current:
            self.current.append(self.prefix)
            self.prefix = ""
        if struck and not self.struck and text != " ":
            text = " ~~" + text[1:] if text[0] == " " else "~~" + text
            self.struck = True
        elif self.struck and not struck:
            text = "~~" + text
            self.struck = False
        self.current.append(text)

    def newline(self) -> None:
        if self.raw:
            return
        if self.struck:
            self.current.append("~~")
            self.struck = False
        line = re.sub("(?<=[^ ]) {2,}", " ", "".join(self.current))
        self.after = " " if line.endswith(" ") else ""
        if line.strip():
            self.lines.append(line.rstrip())
        self.current = []

    def block(self, lines: list[str], struck: bool = False) -> None:
        """Add finished lines as they are."""
        self.newline()
        if lines and self.prefix.strip():
            self.lines.append(self.prefix.rstrip())
            self.prefix = ""
        self.lines += (f"~~{line}~~" for line in lines) if struck else lines

    def finish(self) -> list[str]:
        if self.raw:
            text = "".join(self.current).replace("\r\n", "\n").strip("\n")
            return text.split("\n") if text.strip() else []
        self.newline()
        return self.lines


class _Converter(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = [_Buffer()]
        self.opened: Counter[str] = Counter()   # tags in the stack
        self.lists: list[int | None] = []       # next number, or None for bullets
        self.strikes = [0]      # open struck-out elements, for each buffer
        self.spans: list[bool] = []             # which open <span>s strike out
        self.images = 0
        self.macros: Counter[str] = Counter()
        self.filled = 0
        self.too_complex = False

    # ------------------------------------------------------------- events
    def handle_data(self, data):
        self._write(data)

    def handle_starttag(self, tag, attrs):
        attrs = {name: value or "" for name, value in attrs}
        top = self.stack[-1]
        if top.raw:
            if tag == "br":
                top.write("\n")
            elif tag in _STRUCK:
                top.write("~~")
        elif tag in _BUFFERED:
            self._open(tag, attrs)
        elif tag in _BLOCKS:
            self._start_block(tag, attrs)
        elif tag in _STRUCK:
            self.strikes[-1] += 1
        elif tag == "span":
            self.spans.append("line-through" in attrs.get("style", ""))
            self.strikes[-1] += self.spans[-1]
        elif tag == "sup":
            self._write("^")
        elif tag == "time":
            self._write(attrs.get("datetime", ""))
        elif tag == "ac:emoticon":
            self._write(_emoji(attrs.get("ac:emoji-fallback", ""))
                        or f":{attrs.get('ac:name')}:")
        elif tag == "ac:rich-text-body":
            top.has_body = True
        elif tag in _RESOURCES:
            self._resource(tag, attrs)

    def handle_endtag(self, tag):
        top = self.stack[-1]
        if top.raw and tag != top.tag:
            if tag in _STRUCK:
                top.write("~~")
        elif tag in _BUFFERED:
            if self.opened[tag]:
                while self._close() != tag:
                    pass
        elif tag in _BLOCKS:
            top.newline()
            if tag in ("ul", "ol"):
                del self.lists[-1:]
            elif tag not in ("p", "div", "br"):
                top.prefix = ""
        elif tag in _STRUCK or tag == "span" and self.spans and self.spans.pop():
            self.strikes[-1] = max(0, self.strikes[-1] - 1)

    def result(self) -> tuple[str, list[str]]:
        while len(self.stack) > 1:
            self._close()
        text = "\n".join(self.stack[0].finish())
        left_out = []
        if self.images:
            left_out.append(f"{self.images} image{'s' * (self.images > 1)}")
        if self.macros:
            left_out.append("what these macros show: " + ", ".join(sorted(self.macros)))
        warnings = []
        if left_out:
            warnings.append(f"the text leaves out {' and '.join(left_out)}; open the "
                            "page in Confluence to see it")
        if self.too_complex:
            warnings.append("the page is nested too deeply or has too many merged "
                            "cells, so the text may be out of order")
        return text, warnings

    # ------------------------------------------------------------ helpers
    def _write(self, text: str) -> None:
        self.stack[-1].write(text, self.strikes[-1] > 0)

    def _block(self, lines: list[str]) -> None:
        self.stack[-1].block(lines, self.strikes[-1] > 0)

    def _open(self, tag: str, attrs: dict) -> None:
        if len(self.stack) >= _MAX_DEPTH:
            self.too_complex = True
            return
        if tag == "ac:plain-text-body":
            self.stack[-1].has_body = True
        self.stack.append(_Buffer(tag, attrs))
        self.strikes.append(0)
        self.opened[tag] += 1

    def _start_block(self, tag: str, attrs: dict) -> None:
        top = self.stack[-1]
        top.newline()
        if tag in ("ul", "ol"):
            self.lists.append(None if tag == "ul"
                              else _number(attrs.get("start"), 1, 10**9))
        elif tag == "li":
            mark = "- "
            if self.lists and self.lists[-1] is not None:
                mark = f"{self.lists[-1]}. "
                self.lists[-1] += 1
            top.prefix = "  " * min(len(self.lists) - 1, 10) + mark
        elif tag[0] == "h" and tag[1:].isdigit():
            top.prefix += "#" * int(tag[1:]) + " "

    def _resource(self, tag: str, attrs: dict) -> None:
        kind, *names = _RESOURCES[tag]
        value = next((attrs[name] for name in names if attrs.get(name)), "")
        top = self.stack[-1]
        if top.tag not in ("ac:link", "ac:image"):
            self._write(_named(kind, value))
        elif top.target is None:    # an attachment also names the page it is on
            top.target = kind, value

    # ------------------------------------------------- end of an element
    def _close(self) -> str:
        """Close the innermost buffer and add its text to the one around it."""
        done = self.stack.pop()
        self.strikes.pop()
        self.opened[done.tag] -= 1
        lines, tag, out = done.finish(), done.tag, self.stack[-1]
        if tag in _HIDDEN:
            pass
        elif tag in _CELLS and out.tag == "tr":
            text = "<br>".join(lines).replace("\t", "    ")
            out.cells.append((text, _number(done.attrs.get("rowspan"), 1, 10_000),
                              _number(done.attrs.get("colspan"), 1, 1_000)))
        elif tag == "tr":
            self._block(lines + self._row(out, done.cells))
        elif tag in ("a", "ac:link", "ac:image"):
            self._link(done, " ".join(lines))
        elif tag in _MACROS:
            self._macro(done, lines)
        elif tag == "ac:parameter":
            out.params[done.attrs.get("ac:name", "")] = " ".join(lines)
        elif tag == "ac:task-status":
            out.newline()
            out.prefix = "[x] " if lines == ["complete"] else "[ ] "
        elif tag == "ac:adf-fallback" and out.has_body:
            pass        # the same text again, for older readers
        else:
            out.has_body = out.has_body or tag == "ac:adf-content" and bool(lines)
            self._block(lines)
        return tag

    def _row(self, table: _Buffer, cells: list[tuple[str, int, int]]) -> list[str]:
        """One line. A merged cell is repeated in every row and column it covers."""
        row: list[str] = []
        waiting = iter(cells)
        while True:
            if len(row) in table.merged:
                rows, text = table.merged.pop(len(row))
                if rows > 1:
                    table.merged[len(row)] = rows - 1, text
                row.append(text)
                self.filled += 1
                continue
            cell = next(waiting, None)
            if cell is None:
                break
            text, down, across = cell
            again = text if len(text) <= 100 else "(same cell)"
            if self.filled + across > _MAX_FILL:
                self.too_complex = True
                table.merged.clear()
                down = across = 1
            for i in range(max(across, 1)):
                if down > 1:
                    table.merged[len(row)] = down - 1, again
                row.append(again if i else text)
            self.filled += max(across, 1) - 1
        return ["\t".join(row)] if any(row) else []

    def _link(self, link: _Buffer, text: str) -> None:
        if link.tag == "a":
            href = link.attrs.get("href", "")
            if href and href[0] != "#" and href not in (text, "mailto:" + text):
                text = f"{text} ({href})" if text else href
        elif link.tag == "ac:image":
            self.images += 1
            name = link.target[1] if link.target else ""
            names = dict.fromkeys(filter(None, (name, link.attrs.get("ac:alt"))))
            text = f"{_named('image', ', '.join(names))} {text}".rstrip()
        else:
            kind, name = link.target or ("link", link.attrs.get("ac:anchor", ""))
            if not text or text == name:
                text = _named(kind, name)
            elif link.target:
                text = f"{text} {_named(kind, name)}"
        self._write(link.before + text + link.after)

    def _macro(self, macro: _Buffer, lines: list[str]) -> None:
        name = macro.attrs.get("ac:name") or "macro"
        title = macro.params.get("title", "")
        if name == "status":
            self._write(f"[{title or name}]")
        elif macro.has_body:
            head = title
            if name in _CALLOUTS:
                head = f"[{name}] {title}".rstrip()
            elif name in ("code", "noformat") and title:
                head = title + ":"
            if lines:
                self._block([head, *lines] if head else lines)
        elif name not in _NO_CONTENT:
            value = next((macro.params[key] for key in ("", "key", "title", "jqlQuery",
                                                        "url", "name")
                          if macro.params.get(key)), "")
            self._write(_named(name, value))
            self.macros[name] += 1
