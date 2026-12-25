"""The Socrata page URL: every selected field is quoted, so a field named after a SoQL keyword is read as a field."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from health_data_registry.access import normalise
from health_data_registry.adapters import method_digest
from health_data_registry.adapters import pages as every_page
from health_data_registry.adapters.socrata import PAGE_SIZE, page_url, pages, selected_fields
from health_data_registry.fetch import MAX_URL_LENGTH
from health_data_registry.registry import CatalogEntry, load_registry
from health_data_registry.source_config import SocrataConfig
from health_data_registry.store import RawFetch
from tests.adapters.helpers import entry
from tests.conftest import raw_fetch

# 200 long names: far more than one link the fetcher accepts can name.
WIDE = [f"field_number_{i:04d}_with_a_long_name" for i in range(200)]


def _socrata(select: str = "contract") -> CatalogEntry:
    return entry("socrata", {"select": select})


def test_selected_fields_are_backtick_quoted_and_pages_keep_their_order() -> None:
    url = page_url(
        "https://data.cdc.gov/resource/abcd-1234.json", limit=10, offset=20, fields=["topic", "group"]
    )
    q = parse_qs(urlsplit(url).query)
    assert q["$select"] == ["`group`,`topic`"]
    assert (q["$order"], q["$limit"], q["$offset"]) == ([":id"], ["10"], ["20"])


def test_no_fields_means_no_select() -> None:
    url = page_url("https://data.cdc.gov/resource/abcd-1234.json?$select=x", limit=5, offset=0)
    assert "$select" not in parse_qs(urlsplit(url).query)


def test_a_backtick_in_a_field_name_is_refused() -> None:
    # The names are backtick-quoted, so one inside a name would end the quote and inject SoQL.
    with pytest.raises(ValueError, match="backtick"):
        page_url("https://data.cdc.gov/resource/abcd-1234.json", limit=5, offset=0, fields=["a`,b"])


def test_a_contract_too_wide_for_one_link_is_refused_unless_every_column_is_asked_for() -> None:
    """The fetcher refuses a link over MAX_URL_LENGTH; fetching every column instead is a declared choice."""
    with pytest.raises(ValueError, match="remove `select: contract`"):
        selected_fields(_socrata(), WIDE)
    assert selected_fields(_socrata(select="all"), WIDE, select="all") is None


def test_select_all_sends_no_select_on_any_page() -> None:
    seen: list[str] = []

    def fake(url: str) -> RawFetch:
        seen.append(url)
        return raw_fetch(url, [{"a": "1"}, {"a": "2"}] if len(seen) < 3 else [])

    loaded = list(pages(_socrata(select="all"), fake, fields=WIDE, page_size=2, select="all"))
    assert [len(p.records) for p in loaded] == [2, 2, 0]
    assert all("$select" not in parse_qs(urlsplit(u).query) for u in seen)


def test_a_wide_contract_without_select_all_fetches_nothing() -> None:
    def fake(url: str) -> RawFetch:
        raise AssertionError(f"fetched {url}")

    with pytest.raises(ValueError, match="too many to name in one link"):
        list(pages(_socrata(), fake, fields=WIDE))


def test_the_select_is_decided_once_for_the_whole_load() -> None:
    """A list that fits at offset 0 but not at a long offset is refused before the first page, so one load never
    mixes pages with and without $select."""
    api = _socrata().source.api_url
    base = len(page_url(api, limit=PAGE_SIZE, offset=0, fields=["x"]))
    # One field whose name fills the link to exactly the limit at offset 0.
    name = "x" * (MAX_URL_LENGTH - base + 1)
    assert len(page_url(api, limit=PAGE_SIZE, offset=0, fields=[name])) == MAX_URL_LENGTH
    with pytest.raises(ValueError, match="too many to name in one link"):
        selected_fields(_socrata(), [name])
    # Eleven fewer characters leaves room for a twelve-digit offset, so every page of the load names it.
    short = name[:-11]
    assert selected_fields(_socrata(), [short]) == [short]
    assert len(page_url(api, limit=PAGE_SIZE, offset=10**12 - 1, fields=[short])) <= MAX_URL_LENGTH


def test_the_length_measured_here_is_the_one_the_fetcher_checks() -> None:
    """adapters.scoped passes every link through access.normalise before the fetcher's MAX_URL_LENGTH check."""
    url = page_url(
        "https://data.cdc.gov/resource/abcd-1234.json?$where=year>2020", limit=10, offset=20, fields=WIDE[:50]
    )
    assert normalise(url) == url


def test_a_select_that_fits_is_kept() -> None:
    fields = [f"f{i}" for i in range(50)]
    url = page_url("https://data.cdc.gov/resource/abcd-1234.json", limit=10, offset=0, fields=fields)
    assert len(url) <= MAX_URL_LENGTH
    assert parse_qs(urlsplit(url).query)["$select"] == [
        ",".join(f"`f{i}`" for i in sorted(range(50), key=str))
    ]
    assert selected_fields(_socrata(), fields) == fields


def test_a_backtick_is_refused_even_in_a_select_too_long_for_one_link() -> None:
    with pytest.raises(ValueError, match="backtick"):
        selected_fields(_socrata(), [*WIDE, "a`,b"])


def test_every_column_is_the_default_and_part_of_the_method_digest() -> None:
    """A source that names its columns keeps its snapshot identity; asking for every column is another."""
    assert "select" not in SocrataConfig(select="contract").model_dump(mode="json")
    assert SocrataConfig().model_dump(mode="json")["select"] == "all"
    assert method_digest(entry("socrata", None)) == method_digest(_socrata("all"))
    assert method_digest(_socrata()) != method_digest(_socrata("all"))


@pytest.mark.parametrize(
    ("dataset", "named"),
    [("cdc_nndss_weekly", False), ("cdc_nwss_h5", True), ("cdc_nwss_measles", True), ("cdc_nwss_mpox", True)],
)
def test_a_catalogued_source_asks_for_every_column_unless_it_says_otherwise(
    dataset: str, named: bool
) -> None:
    seen: list[str] = []

    def fake(url: str) -> RawFetch:
        seen.append(url)
        return raw_fetch(url, [])

    ds = load_registry().get(dataset)
    scope = {"state_territory": frozenset({"mi"})} if named else None  # nwss is asked by state
    list(every_page(ds.entry, fake, fields=[c.source_field for c in ds.contract.columns], scope=scope))
    assert ("$select" in parse_qs(urlsplit(seen[0]).query)) is named
