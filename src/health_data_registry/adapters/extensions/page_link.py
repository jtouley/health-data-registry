"""page_link (hook resolve): the one file a publisher's page links under a declared link text.

For a publisher whose file changes address with each edition (a ``?rev=`` query, a new folder) while the words of
the link on its page stay. The catalog's ``api_url`` is the page; this reads the bytes the core fetched from it and
returns the one link whose whole text, as a reader sees it, is the declared text.

The text is matched exactly, never as a pattern. Refused rather than guessed: a page larger than ``max_bytes``,
no link with that text, and links with that text that lead to different places. The link returned is not yet
trusted: the core reads a relative one against the page, holds it, and every redirect from it, to the entry's own
hosts and ``scope_paths`` before each request (https only; ADR 0016, section 4); nothing here fetches anything.
"""

from __future__ import annotations

from pydantic import Field

from health_data_registry.adapters.extensions import Extension, ExtensionLayoutRefused, register
from health_data_registry.adapters.html import PageTooLarge, parse_html
from health_data_registry.source_config import Strict

MAX_LINK = 2048


class Args(Strict):
    link_text: str = Field(min_length=3, max_length=200)
    max_bytes: int = Field(default=2_000_000, ge=1_000, le=5_000_000)


def resolve(args: Args, content: bytes, url: str) -> str:
    """The link, as the page writes it (the core reads a relative one against the page), under the declared text."""
    if len(content) > args.max_bytes:
        raise ExtensionLayoutRefused(
            f"the page is {len(content):,} bytes, past the {args.max_bytes:,}-byte limit"
        )
    wanted = " ".join(args.link_text.split())
    try:
        page = parse_html(content)
    except PageTooLarge as e:
        raise ExtensionLayoutRefused(str(e)) from e
    found = {
        el.attrs["href"].strip()
        for el in page.iter()
        if el.tag == "a" and el.attrs.get("href", "").strip() and el.text() == wanted
    }
    if len(found) != 1:
        raise ExtensionLayoutRefused(
            f"the page links {len(found)} files as {wanted!r}, not one, so which to read can't be told"
        )
    link = found.pop()
    if len(link) > MAX_LINK or any(c in link for c in "\\ "):
        raise ExtensionLayoutRefused("the page's link is not a plain link")
    return link


EXTENSION = register(
    Extension(
        name="page_link",
        hook="resolve",
        args_model=Args,
        run=resolve,
        summary=(
            "The file to read is the one the publisher's page links under the declared link text; the core checks "
            "it against the entry's own hosts and paths."
        ),
    )
)
