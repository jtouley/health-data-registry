"""A small, safe HTML reader: a tree from the standard library's parser, and a few CSS selectors.

Server-rendered pages only: no script runs, nothing is loaded from the network, and entities are decoded by the
standard parser (HTML has no external entities). Supported selectors, enough to name a table or a field:

    tag   #id   .class   [attr]   [attr="value"]   compounds of these (``table#cases.wide``)
    descendant (``div.entry h1``) and child (``ul > li``) combinators, and comma-separated groups

Anything else is refused when the catalog loads (``parse_selector``), never half-matched.

The tree follows HTML's implied end tags for the elements a table or a list is built from: a new cell closes the
open cell, a new row closes the open row (and its cell), a new ``thead``/``tbody``/``tfoot`` closes the open section,
and a new ``li``/``p``/``dt``/``dd``/``option`` closes the open one, as a browser builds them. ``Element.text``
collapses runs of whitespace to one space, as a browser shows the text; that is the only normalisation done, and
html_table's records say so.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Final

VOID: Final = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}
)
SKIP_TEXT: Final = frozenset({"script", "style", "template", "noscript"})
BREAKS: Final = frozenset(
    {
        "br",
        "p",
        "div",
        "li",
        "tr",
        "td",
        "th",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "section",
        "article",
        "dd",
        "dt",
    }
)
# a <sup> that reads as part of a number when it follows a digit: it starts with a digit, or a sign and a digit
_RAISED_NUMBER: Final = re.compile(r"[+\u2212\u2013-]?\d")
MAX_DEPTH: Final = 512
MAX_NODES: Final = 2_000_000


# HTML's optional end tags (WHATWG HTML, 13.1.2.4): starting the key closes an open element of these tags, as long
# as no element in ``_SCOPE`` (a nested table or list) sits between them.
_IMPLIED_CLOSE: Final[dict[str, frozenset[str]]] = {
    "td": frozenset({"td", "th"}),
    "th": frozenset({"td", "th"}),
    "tr": frozenset({"tr", "td", "th"}),
    "thead": frozenset({"thead", "tbody", "tfoot", "tr", "td", "th"}),
    "tbody": frozenset({"thead", "tbody", "tfoot", "tr", "td", "th"}),
    "tfoot": frozenset({"thead", "tbody", "tfoot", "tr", "td", "th"}),
    "li": frozenset({"li"}),
    "dt": frozenset({"dt", "dd"}),
    "dd": frozenset({"dt", "dd"}),
    "option": frozenset({"option"}),
    "p": frozenset({"p"}),
}
_SCOPE: Final[dict[str, frozenset[str]]] = {
    "td": frozenset({"table"}), "th": frozenset({"table"}), "tr": frozenset({"table"}),
    "thead": frozenset({"table"}), "tbody": frozenset({"table"}), "tfoot": frozenset({"table"}),
    "li": frozenset({"ul", "ol", "table"}), "dt": frozenset({"dl", "table"}), "dd": frozenset({"dl", "table"}),
    "option": frozenset({"select", "datalist"}), "p": frozenset({"table", "div", "section", "article", "li", "td", "th"}),
}  # fmt: skip


class SelectorError(ValueError):
    """A selector this reader does not support."""


class PageTooLarge(ValueError):
    """A page too large or too deeply nested to read; the adapters refuse it as a layout change."""


@dataclass(eq=False)  # compared by identity: a value comparison would walk parent and children without end
class Element:
    tag: str
    attrs: dict[str, str]
    children: list[Element | str] = field(default_factory=list)
    parent: Element | None = None

    def iter(self) -> Iterator[Element]:
        """This element and every element below it, in document order."""
        stack: list[Element] = [self]
        while stack:
            el = stack.pop()
            yield el
            stack.extend(reversed([c for c in el.children if isinstance(c, Element)]))

    def text(self) -> str:
        """The element's text content with whitespace runs collapsed to one space (script and style left out)."""
        # a line break or a block's edge separates words, as a browser shows them
        return " ".join(flow(self, BREAKS, " ").split())

    def classes(self) -> set[str]:
        return set(self.attrs.get("class", "").split())


def flow(element: Element, breaks: frozenset[str], edge: str) -> str:
    """The element's text in document order, nothing collapsed: ``edge`` on each side of an element in ``breaks``,
    script and style left out, and ``^`` before a number raised against a number."""
    parts: list[str] = []
    stack: list[Element | str] = [element]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            parts.append(node)
        elif node.tag not in SKIP_TEXT:
            if raises_a_number(node, parts):
                parts.append("^")
            around = [edge] if node.tag in breaks else []
            stack.extend([*around, *reversed(node.children), *around])
    return "".join(parts)


def raises_a_number(node: Element, before: list[str]) -> bool:
    """Whether ``node`` is a superscript that the plain text would run into the number before it: 10<sup>5</sup>
    must read 10^5, never 105. ``before`` is the text read so far. A space shown between them already keeps them
    apart, and every other superscript (letters, marks, after a word) reads as it always has."""
    if node.tag != "sup":
        return False
    last = next((part for part in reversed(before) if part), "")
    if not last[-1:].isdecimal():
        return False
    start = ""  # the superscript's first two characters, across any inline elements inside it
    stack: list[Element | str] = [node]
    while stack and len(start) < 2:
        inner = stack.pop()
        if isinstance(inner, str):
            start += inner
        elif inner.tag in BREAKS:
            break
        elif inner.tag not in SKIP_TEXT:
            stack.extend(reversed(inner.children))
    return _RAISED_NUMBER.match(start) is not None


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = Element("#document", {})
        self.open: list[Element] = [self.root]
        self.nodes = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES or len(self.open) > MAX_DEPTH:
            raise PageTooLarge("the page is too large or too deeply nested to read")
        self._close_implied(tag)
        el = Element(tag, {k: v or "" for k, v in attrs}, parent=self.open[-1])
        self.open[-1].children.append(el)
        if tag not in VOID:
            self.open.append(el)

    def _close_implied(self, tag: str) -> None:
        closes = _IMPLIED_CLOSE.get(tag)
        if closes is None:
            return
        stop = _SCOPE.get(tag, frozenset())
        outermost = None  # a new row closes its open cell and the row itself, so the outermost match wins
        for i in range(len(self.open) - 1, 0, -1):
            t = self.open[i].tag
            if t in stop:
                break
            if t in closes:
                outermost = i
        if outermost is not None:
            del self.open[outermost:]

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in VOID:
            self.open.pop()

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.open) - 1, 0, -1):
            if self.open[i].tag == tag:
                del self.open[i:]
                return

    def handle_data(self, data: str) -> None:
        self.nodes += 1
        if self.nodes > MAX_NODES:
            raise PageTooLarge("the page is too large or too deeply nested to read")
        self.open[-1].children.append(data)


_BOMS: Final = (
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)
# The labels browsers read as Windows-1252.
_LATIN_1: Final = frozenset({"iso-8859-1", "iso8859-1", "latin-1", "latin1", "l1", "ascii", "us-ascii"})
# The other sets a page may name, by label: the single-byte and East Asian ones the web uses. A list, because Python
# also answers to names that are no page's character set (rot13, unicode-escape) or can't be one that was just read
# as ASCII (utf-16, u32, utf-7).
_PAGE_CHARSET: Final = re.compile(
    r"iso-?8859-(?:[2-9]|1[0-6])|cp(?:125[0-8]|874)|koi8-[ru]|macintosh|big5(?:-hkscs)?|gb2312|gbk|gb18030"
    r"|shift-jis|sjis|euc-(?:jp|kr)"
)
# <meta charset=x>, or <meta http-equiv=Content-Type content="text/html; charset=x">
_META_CHARSET: Final = re.compile(rb"<meta\b[^>]*?charset\s*=\s*[\"']?\s*([A-Za-z0-9._:-]+)", re.IGNORECASE)


def _decode(content: bytes) -> str:
    """The page's text: by its byte-order mark, else as UTF-8 when it is valid UTF-8, else by the character set its
    own <meta> in the first 1024 bytes declares (Latin-1 and ASCII read as Windows-1252, as browsers read them),
    else as UTF-8 with the unreadable bytes replaced."""
    for bom, name in _BOMS:
        if content.startswith(bom):
            return content.decode(name, "replace")
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError:
        pass
    declared = _META_CHARSET.search(content[:1024])
    name = (
        ""
        if declared is None
        else declared[1].decode("ascii").lower().replace("_", "-").replace("windows-", "cp")
    )
    if name in _LATIN_1:
        name = "cp1252"
    if _PAGE_CHARSET.fullmatch(name):
        try:
            return content.decode(name, "replace")
        except LookupError:  # iso-8859-12 was never made
            pass
    return content.decode("utf-8", "replace")


def parse_html(content: bytes | str) -> Element:
    text = _decode(content) if isinstance(content, bytes) else content
    b = _Builder()
    b.feed(text)
    b.close()
    return b.root


_COMPOUND: Final = re.compile(
    r"(?P<tag>[a-zA-Z][a-zA-Z0-9-]*|\*)?(?P<rest>(?:#[\w-]+|\.[\w-]+|\[[\w-]+(?:=\"[^\"]*\")?\])*)"
)
_PART: Final = re.compile(r"#([\w-]+)|\.([\w-]+)|\[([\w-]+)(?:=\"([^\"]*)\")?\]")


@dataclass(frozen=True)
class Compound:
    tag: str | None
    id: str | None
    classes: tuple[str, ...]
    attrs: tuple[tuple[str, str | None], ...]

    def matches(self, el: Element) -> bool:
        if self.tag is not None and el.tag != self.tag:
            return False
        if self.id is not None and el.attrs.get("id") != self.id:
            return False
        if not set(self.classes) <= el.classes():
            return False
        return all(k in el.attrs and (v is None or el.attrs[k] == v) for k, v in self.attrs)


Selector = tuple[tuple[str, Compound], ...]  # (combinator before it: "" first, " " or ">") per compound


def _compound(text: str) -> Compound:
    m = _COMPOUND.fullmatch(text)
    if m is None or not text:
        raise SelectorError(f"{text!r} is not a supported selector")
    tag = m.group("tag")
    ident, classes, attrs = None, [], []
    for p in _PART.finditer(m.group("rest") or ""):
        if p.group(1):
            ident = p.group(1)
        elif p.group(2):
            classes.append(p.group(2))
        else:
            attrs.append((p.group(3), p.group(4)))
    return Compound(None if tag in (None, "*") else tag.lower(), ident, tuple(classes), tuple(attrs))


def parse_selector(text: str) -> list[Selector]:
    """The selector groups of ``text``; SelectorError for anything outside the supported subset."""
    groups = []
    for group in text.split(","):
        tokens = re.sub(r"\s*>\s*", " > ", group.strip()).split()
        if not tokens or tokens[0] == ">" or tokens[-1] == ">":
            raise SelectorError(f"{text!r} is not a supported selector")
        parts: list[tuple[str, Compound]] = []
        comb = ""
        for tok in tokens:
            if tok == ">":
                if comb == ">":
                    raise SelectorError(f"{text!r} is not a supported selector")
                comb = ">"
                continue
            parts.append((comb if parts else "", _compound(tok)))
            comb = " "
        groups.append(tuple(parts))
    return groups


def _matches_memo(el: Element, sel: Selector, depth: int, memo: dict[tuple[int, int], bool]) -> bool:
    key = (id(el), depth)
    cached = memo.get(key)
    if cached is not None:
        return cached
    comb, last = sel[depth - 1]
    if not last.matches(el):
        memo[key] = False
        return False
    if depth == 1:
        memo[key] = True
        return True
    parent = el.parent
    if comb == ">":
        res = parent is not None and _matches_memo(parent, sel, depth - 1, memo)
        memo[key] = res
        return res
    while parent is not None:
        if _matches_memo(parent, sel, depth - 1, memo):
            memo[key] = True
            return True
        parent = parent.parent
    memo[key] = False
    return False


def select(root: Element, selector: str) -> list[Element]:
    """Every element under ``root`` that a selector group matches, in document order, each once."""
    groups = parse_selector(selector)
    memos: list[dict[tuple[int, int], bool]] = [{} for _ in groups]
    return [
        el
        for el in root.iter()
        if el is not root and any(_matches_memo(el, g, len(g), m) for g, m in zip(groups, memos, strict=True))
    ]
