"""page_attributes (hook parse): facts an item page carries in attributes, not text, read as written.

Two kinds, each a named field:

- ``class_prefix``: the one element the selector matches carries a class token starting with the prefix; the
  value is the rest of the token as written (``abstract-category-hiv-prevention`` with prefix
  ``abstract-category-`` gives ``hiv-prevention``). Several such tokens: the first in sorted order. None: empty.
- ``href``: the first element the selector matches whose ``href`` starts with ``href_prefix``; the value is that
  link as written. None: empty. A link is only kept, never fetched (it may point to a file the source never reads,
  such as a poster PDF). The prefix names one of the source's own catalogued hosts; the catalog refuses another.

``where`` keeps only elements whose attributes have exactly the given values (a link titled "Download Poster").
``exactly_one: true`` refuses a page where the selector doesn't match exactly one element, so a changed page is
refused rather than read from the wrong element. Nothing is renamed, computed or dropped.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from pydantic import Field, field_validator, model_validator

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, register
from health_data_registry.adapters.html import Element, parse_html, select
from health_data_registry.source_config import Strict, check_selector


class Attribute(Strict):
    selector: str
    kind: Literal["class_prefix", "href"]
    class_prefix: str | None = Field(default=None, min_length=1, max_length=100)
    href_prefix: str | None = Field(default=None, pattern=r"^https://[^/\s]+/")
    exactly_one: bool = False
    # Exact attribute values the element must also have (a link's title, "Download Poster"): for values the
    # selector syntax can't hold, such as text with spaces.
    where: dict[str, str] = Field(default_factory=dict, max_length=5)

    @field_validator("selector")
    @classmethod
    def _selector(cls, v: str) -> str:
        return check_selector(v)

    @model_validator(mode="after")
    def _kind(self) -> Attribute:
        if (self.kind == "class_prefix") != (self.class_prefix is not None):
            raise ValueError("class_prefix is given exactly for kind class_prefix")
        if (self.kind == "href") != (self.href_prefix is not None):
            raise ValueError("href_prefix is given exactly for kind href")
        return self


class Args(Strict):
    fields: dict[str, Attribute] = Field(min_length=1, max_length=20)


def linked_hosts(args: Mapping[str, Any]) -> set[str]:
    """The host (with any port or user name, as written) of each href_prefix in a source's arguments."""
    prefixes = [s.href_prefix for s in Args.model_validate(args).fields.values() if s.href_prefix]
    return {p.split("/")[2] for p in prefixes}  # the pattern holds each to "https://<host>/..."


def _value(spec: Attribute, hits: list[Element]) -> str | None:
    if spec.class_prefix is not None:
        prefix = spec.class_prefix
        tokens = sorted(
            t[len(prefix) :]
            for el in hits[:1]
            for t in el.classes()
            if t.startswith(prefix) and len(t) > len(prefix)
        )
        if len(tokens) > 1:  # two categories on one page: keeping one would drop the other, so refuse
            raise ExtensionLayoutRefused(
                f"the page has {len(tokens)} {prefix}* classes ({', '.join(tokens)}), not one; nothing is guessed"
            )
        return tokens[0] if tokens else None
    prefix = spec.href_prefix or ""
    links = [el.attrs.get("href", "") for el in hits]
    return next((h for h in links if h.startswith(prefix)), None)


def parse(args: Args, content: bytes, url: str) -> list[dict[str, str | None]]:
    doc = parse_html(content)
    rec: dict[str, str | None] = {}
    for name, spec in args.fields.items():
        hits = [
            el
            for el in select(doc, spec.selector)
            if all(el.attrs.get(k) == v for k, v in spec.where.items())
        ]
        if spec.exactly_one and len(hits) != 1:
            raise ExtensionLayoutRefused(
                f"{url} has {len(hits)} elements for {name}, not one; the page's layout may have changed"
            )
        rec[name] = _value(spec, hits)
    return [rec]


EXTENSION = register(
    Extension(
        name="page_attributes",
        hook="parse",
        args_model=Args,
        run=parse,
        summary="Facts an item page carries in a class token or a link, read as written; links are kept, not fetched.",
    )
)
