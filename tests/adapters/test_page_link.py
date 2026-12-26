"""page_link (resolve) and https_file reading through it, over tiny hand-written pages (hard rule 5)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.access import ScopeRefused
from health_data_registry.adapters import pages
from health_data_registry.adapters.extensions import ExtensionLayoutRefused
from health_data_registry.adapters.extensions import page_link as pl
from tests.adapters.helpers import HOST, Site, entry, published

PAGE_URL = f"https://{HOST}/toy/data"  # the catalog's api_url (helpers.entry)
FILE_URL = f"https://{HOST}/files/Doses.csv?rev=abc&hash=DEF"
CSV = b"County,Doses\nToyville,3\n"
TEXT = "Doses - Previous Seasons"


def page(*links: tuple[str, str]) -> bytes:
    return (
        "<html><body>" + "".join(f'<p><a href="{h}">{t}</a></p>' for h, t in links) + "</body></html>"
    ).encode()


HREF = "/files/Doses.csv?rev=abc&hash=DEF"


def run(content: bytes, **args: Any) -> str:
    return pl.resolve(pl.Args.model_validate({"link_text": TEXT, **args}), content, PAGE_URL)


def test_the_link_is_found_by_its_whole_text_however_the_page_wraps_it() -> None:
    wrapped = page(("/files/Doses.csv?rev=abc&amp;hash=DEF", "Doses -\n  <b>Previous</b> Seasons"))
    assert run(wrapped) == HREF
    # the same file linked twice (a picture and a heading) is one file
    assert run(page((HREF, TEXT), (HREF, TEXT), ("/other.csv", "Other"))) == HREF


@pytest.mark.parametrize(
    ("content", "match"),
    [
        (page(("/a.csv", "Doses")), "links 0 files"),
        (page(("/a.csv", TEXT), ("/b.csv", TEXT)), "links 2 files"),
        (page(("/a b.csv", TEXT)), "plain link"),
    ],
    ids=["no such text", "two files", "a space in the link"],
)
def test_refused_rather_than_guessed(content: bytes, match: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=match):
        run(content)


def test_a_page_past_the_cap_is_refused_and_the_cap_is_bounded() -> None:
    with pytest.raises(ExtensionLayoutRefused, match="byte limit"):
        run(b" " * 1_001 + page((FILE_URL, TEXT)), max_bytes=1_000)
    with pytest.raises(ValidationError):
        pl.Args.model_validate({"link_text": TEXT, "max_bytes": 10_000_000})


def resolving(scope: str) -> Any:
    return entry(
        "https_file",
        {"format": "csv"},
        extensions=[{"name": "page_link", "hook": "resolve", "args": {"link_text": TEXT}}],
        scope_paths=[scope],
    )


def test_https_file_reads_the_linked_file_and_cites_the_page() -> None:
    site = Site({PAGE_URL: page((HREF, TEXT)), FILE_URL: CSV})
    data, index = list(pages(resolving(r"/files/Doses\.csv"), site))
    assert site.calls == [PAGE_URL, FILE_URL]
    assert published(data) == [{"County": "Toyville", "Doses": "3"}]
    assert data.provenance["resolved_from"] == PAGE_URL and index.records == []


def test_a_link_outside_the_declared_paths_is_never_fetched() -> None:
    site = Site({PAGE_URL: page((HREF, TEXT))})
    with pytest.raises(ScopeRefused):
        list(pages(resolving(r"/elsewhere/.*\.csv"), site))
    assert site.calls == [PAGE_URL]
