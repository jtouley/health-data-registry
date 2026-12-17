"""block_text (hook parse): an element's text with its paragraphs kept as lines, as a reader sees them.

A listing's ``fields`` read text with every run of white space made one space, so a body of several paragraphs
("Background", "Methods", ...) loses its structure. This reads the one element each selector names with a line
break at every paragraph, heading, list item, table row and line break; spaces inside a line are collapsed, and
empty lines dropped (a line break in the page source starts a line too). Script and style text is left out. No
word is changed or dropped.

Refused, never guessed: a selector that doesn't match exactly one element on the page.
"""

from __future__ import annotations

from typing import Final

from pydantic import Field, field_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, register
from health_data_registry.adapters.html import SKIP_TEXT, Element, parse_html, select
from health_data_registry.source_config import Strict, check_selector, match_whole

LINE_BREAKS: Final = frozenset(
    {"p", "br", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "tr", "blockquote"}
)
_NAME: Final = r"[a-z][a-z0-9_]{1,40}"


class Args(Strict):
    fields: dict[str, str] = Field(min_length=1, max_length=20)  # field name -> selector

    @field_validator("fields")
    @classmethod
    def _selectors(cls, v: dict[str, str]) -> dict[str, str]:
        for name, sel in v.items():
            if match_whole(_NAME, name) is None:
                raise ValueError(f"block_text field name {name!r} must be lower case letters, digits and _")
            check_selector(sel)
        return v


_BREAK: Final = "\n"


def lines(el: Element) -> str:
    """The element's text, one line per block, spaces inside a line collapsed, empty lines dropped."""
    parts: list[str] = []
    stack: list[Element | str] = [el]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            parts.append(node)
        elif node.tag not in SKIP_TEXT:
            edge = [_BREAK] if node.tag in LINE_BREAKS else []
            stack.extend([*edge, *reversed(node.children), *edge])
    raw = "".join(parts).replace("\xa0", " ").replace("\r", _BREAK)
    out = [" ".join(line.split()) for line in raw.split(_BREAK)]
    return _BREAK.join(line for line in out if line)


def parse(args: Args, content: bytes, url: str) -> list[dict[str, str]]:
    doc = parse_html(content)
    rec: dict[str, str] = {}
    for name, selector in args.fields.items():
        hits = select(doc, selector)
        if len(hits) != 1:
            raise ExtensionLayoutRefused(
                f"{url} has {len(hits)} elements for {name}, not one; the page's layout may have changed"
            )
        rec[name] = lines(hits[0])
    return [rec]


EXTENSION = register(
    Extension(
        name="block_text",
        hook="parse",
        args_model=Args,
        run=parse,
        summary="One element's text with its paragraphs kept as lines; no word changed or dropped.",
    )
)
