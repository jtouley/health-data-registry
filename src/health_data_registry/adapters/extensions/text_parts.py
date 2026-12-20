"""text_parts (hook parse): the parts of one printed element's text, each kept exactly as printed.

Item pages often print two facts in one element, such as a heading "957 – Lenacapavir uptake in ...", the number
and the title together. This reads the one element ``selector`` matches (its text as a browser shows it, runs of
white space as one space) and matches ``pattern`` (RE2, linear time) against the whole of it; each group is one
field, named by ``into`` in order, holding that part of the text as printed. As a page field's pattern does
(source_config.PageField), it keeps parts of what the page prints and never changes a character of them. Keep the
element's whole text with a listing field too, so the raw record holds it as printed.

Refused, never guessed: a selector that doesn't match exactly one element, text the pattern doesn't match whole,
or a group that is empty.
"""

from __future__ import annotations

from typing import Final

from pydantic import Field, field_validator, model_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, register
from health_data_registry.adapters.html import parse_html, select
from health_data_registry.source_config import Strict, check_selector, match_whole, safe_pattern

_NAME: Final = r"[a-z][a-z0-9_]{1,40}"


class Args(Strict):
    selector: str
    pattern: str
    into: list[str] = Field(min_length=1, max_length=9)

    @field_validator("selector")
    @classmethod
    def _selector(cls, v: str) -> str:
        return check_selector(v)

    @field_validator("into")
    @classmethod
    def _names(cls, v: list[str]) -> list[str]:
        for name in v:
            if match_whole(_NAME, name) is None:
                raise ValueError(f"text_parts field name {name!r} must be lower case letters, digits and _")
        if len(set(v)) != len(v):
            raise ValueError("text_parts names each field once")
        return v

    @model_validator(mode="after")
    def _groups(self) -> Args:
        safe_pattern(self.pattern, groups=len(self.into))
        return self


def parse(args: Args, content: bytes, url: str) -> list[dict[str, str]]:
    hits = select(parse_html(content), args.selector)
    if len(hits) != 1:
        raise ExtensionLayoutRefused(
            f"{url} has {len(hits)} elements for {', '.join(args.into)}, not one; the page's layout may have changed"
        )
    text = hits[0].text()
    m = match_whole(args.pattern, text)
    if m is None:
        raise ExtensionLayoutRefused(
            f"{url} prints {', '.join(args.into)} in a form the catalog doesn't describe; the page's layout may "
            "have changed"
        )
    parts = {name: m.group(i + 1) or "" for i, name in enumerate(args.into)}
    empty = [name for name, value in parts.items() if not value.strip()]
    if empty:
        raise ExtensionLayoutRefused(f"{url} prints no {', '.join(empty)} where the catalog expects one")
    return [parts]


EXTENSION = register(
    Extension(
        name="text_parts",
        hook="parse",
        args_model=Args,
        run=parse,
        summary="The parts of one printed element's text (a heading's number and title), each exactly as printed.",
    )
)
