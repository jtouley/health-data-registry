"""The listing parse extensions on small hand-written pages: block_text, sidebar_fields, page_attributes and
text_parts. Each is pure (sockets are off here), refuses rather than guesses, and keeps every value as printed."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry.adapters.extensions import EXTENSIONS, ExtensionLayoutRefused, _load
from tests.adapters.helpers import HOST, entry

_load()


def run_parse(name: str, args: dict[str, Any], html: str) -> dict[str, Any]:
    ext = EXTENSIONS[name]
    out = ext.run(ext.args_model.model_validate(args), html.encode(), "https://example.org/item/1/")
    assert len(out) == 1
    return dict(out[0])


# ------------------------------------------------------------------------------------------------- block_text

BODY = (
    '<article><div class="entry-content"><h3>Background</h3><p>First  line,\n wrapped.</p>'
    "<p>Second<br>and third.</p><script>x()</script><ul><li>one</li><li>two</li></ul></div></article>"
)


def test_block_text_keeps_paragraphs_as_lines() -> None:
    got = run_parse("block_text", {"fields": {"body": "div.entry-content"}}, BODY)
    # a line break in the page source starts a line too; no word is changed or dropped, script text is left out
    assert got == {"body": "Background\nFirst line,\nwrapped.\nSecond\nand third.\none\ntwo"}


@pytest.mark.parametrize("html", ["<p>none</p>", BODY + BODY])
def test_block_text_needs_exactly_one_element(html: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match="not one"):
        run_parse("block_text", {"fields": {"body": "div.entry-content"}}, html)


@pytest.mark.parametrize("fields", [{"Body": "p"}, {"body": "p:first-child"}, {}])
def test_block_text_arguments_are_checked(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        EXTENSIONS["block_text"].args_model.model_validate({"fields": fields})


# ------------------------------------------------------------------------------------------------- sidebar_fields

SIDEBAR = {
    "block_selector": "div.side",
    "label_selector": "h4",
    "value_selector": "div.val",
    "labels": ["Abstract Number", "Authors", "Session Title"],
    "required": ["Abstract Number"],
}


def side(label: str, value: str) -> str:
    return f'<div class="side"><h4>{label}</h4><div class="val">{value}</div></div>'


def test_sidebar_fields_reads_labelled_blocks_as_printed() -> None:
    html = (
        side(" abstract  NUMBER ", "957")
        + side("Authors", "A. B,  C. D")
        + side("Other", "x")
        + "<div class='side'><h4>Lone</h4></div>"
    )
    assert run_parse("sidebar_fields", SIDEBAR, html) == {
        "Abstract Number": "957",
        "Authors": "A. B, C. D",
        "Session Title": None,
    }


@pytest.mark.parametrize(
    ("html", "message"),
    [
        (side("Authors", "x"), "doesn't show 'Abstract Number'"),
        (side("Authors", "x") * 2 + side("Abstract Number", "1"), "twice"),
    ],
)
def test_sidebar_fields_refuses(html: str, message: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=message):
        run_parse("sidebar_fields", SIDEBAR, html)


@pytest.mark.parametrize(
    "args",
    [
        {**SIDEBAR, "labels": ["A", "a"]},
        {**SIDEBAR, "required": ["Missing"]},
        {**SIDEBAR, "block_selector": "div:first-child"},
        {**SIDEBAR, "extra": 1},
    ],
)
def test_sidebar_fields_arguments_are_checked(args: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EXTENSIONS["sidebar_fields"].args_model.model_validate(args)


# ------------------------------------------------------------------------------------------------- page_attributes

ATTRS = {
    "fields": {
        "kind": {"selector": "article.abstract", "kind": "class_prefix", "class_prefix": "type-", "exactly_one": True},
        "poster": {"selector": "a[title]", "where": {"title": "Download Poster"}, "kind": "href",
                   "href_prefix": "https://example.org/"},
    }
}  # fmt: skip


def test_page_attributes_reads_class_tokens_and_links_as_written() -> None:
    html = (
        '<article class="abstract type-oral other"></article>'
        '<a title="Share" href="https://example.org/share">s</a>'
        '<a title="Download Poster" href="https://elsewhere.org/p.pdf">p</a>'
        '<a title="Download Poster" href="https://example.org/up/p-1.pdf">p</a>'
    )
    assert run_parse("page_attributes", ATTRS, html) == {
        "kind": "oral",
        "poster": "https://example.org/up/p-1.pdf",
    }
    bare = '<article class="abstract"></article>'
    assert run_parse("page_attributes", ATTRS, bare) == {"kind": None, "poster": None}


def test_page_attributes_refuses_two_class_tokens_rather_than_keep_one() -> None:
    html = '<article class="abstract type-poster type-oral other"></article>'
    with pytest.raises(ExtensionLayoutRefused, match=r"2 type-\* classes \(oral, poster\), not one"):
        run_parse("page_attributes", ATTRS, html)


def test_page_attributes_refuses_a_page_without_its_one_element() -> None:
    with pytest.raises(ExtensionLayoutRefused, match="2 elements for kind"):
        run_parse("page_attributes", ATTRS, '<article class="abstract"></article>' * 2)


@pytest.mark.parametrize(
    "spec",
    [
        {"selector": "a", "kind": "href"},
        {"selector": "a", "kind": "href", "href_prefix": "http://example.org/"},
        {"selector": "a", "kind": "class_prefix"},
        {"selector": "a", "kind": "class_prefix", "class_prefix": "x-", "href_prefix": "https://e.org/"},
    ],
)
def test_page_attributes_arguments_are_checked(spec: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EXTENSIONS["page_attributes"].args_model.model_validate({"fields": {"f": spec}})


# ------------------------------------------------------------------------------------------------- text_parts

PARTS = {
    "selector": "h1",
    "pattern": r"([A-Za-z0-9][A-Za-z0-9.-]*)\s+[–—-]\s+(.+)",
    "into": ["number", "title"],
}


@pytest.mark.parametrize(
    ("heading", "number", "title"),
    [
        (
            "957 – Lenacapavir  uptake",
            "957",
            "Lenacapavir uptake",
        ),  # runs of spaces read as a browser shows them
        ("Y-12 — A title - with a dash", "Y-12", "A title - with a dash"),
        ("1.2 - Short", "1.2", "Short"),
    ],
)
def test_text_parts_keeps_each_part_as_printed(heading: str, number: str, title: str) -> None:
    assert run_parse("text_parts", PARTS, f"<h1>{heading}</h1>") == {"number": number, "title": title}


@pytest.mark.parametrize(
    ("html", "message"),
    [
        ("<h1>No number here</h1>", "form the catalog doesn't describe"),
        ("<h2>957 – Title</h2>", "0 elements"),
        ("<h1>1 – a</h1><h1>2 – b</h1>", "2 elements"),
    ],
)
def test_text_parts_refuses(html: str, message: str) -> None:
    with pytest.raises(ExtensionLayoutRefused, match=message):
        run_parse("text_parts", PARTS, html)


def test_text_parts_refuses_an_empty_part() -> None:
    args = {**PARTS, "pattern": r"([0-9]*)\s*[–-]\s*(.+)"}
    with pytest.raises(ExtensionLayoutRefused, match="prints no number"):
        run_parse("text_parts", args, "<h1>– A title</h1>")


@pytest.mark.parametrize(
    "args",
    [
        {**PARTS, "into": ["number"]},  # two groups, one name
        {**PARTS, "into": ["number", "number"]},
        {**PARTS, "into": ["Number", "title"]},
        {**PARTS, "pattern": r"(a)(?<=b)(c)"},  # not RE2
        {**PARTS, "selector": "h1:first-child"},
    ],
)
def test_text_parts_arguments_are_checked(args: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        EXTENSIONS["text_parts"].args_model.model_validate(args)


def _keeping(prefix: str) -> Any:
    spec = {"selector": "a", "kind": "href", "href_prefix": prefix}
    use = {"name": "page_attributes", "hook": "parse", "args": {"fields": {"poster": spec}}}
    return entry("html_table", {"shape": "table", "table_selector": "table"}, extensions=[use])


def test_a_link_prefix_on_the_sources_own_host_loads() -> None:
    assert _keeping(f"https://{HOST}/up/")


@pytest.mark.parametrize(
    "prefix",
    ["https://elsewhere.org/", f"https://{HOST}.elsewhere.org/", f"https://{HOST}@elsewhere.org/"],
)
def test_a_link_prefix_on_another_host_is_refused_at_load(prefix: str) -> None:
    with pytest.raises(ValidationError, match="only on the source's own hosts"):
        _keeping(prefix)
