"""A live read fetches only the pages its question's places need (#593): declared page places, the scope built from
a question, the in-memory read reused only when it holds those pages, and the tools that record their places.

Synthetic pages only (tests/mdhhs_sti_pages.py); nothing is fetched from a publisher.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from pydantic import ValidationError

from health_data_registry import analysis, tools
from health_data_registry.live import asked_places, asking, asks_places, covers, page_scope
from health_data_registry.query import Engine, place_match_key
from health_data_registry.registry import Registry, load_registry
from tests.adapters.helpers import Site, entry
from tests.mdhhs_sti_pages import PLACES, page, read_live, site_pages, url

ROOT = Path(__file__).resolve().parents[1]
DS = "mdhhs_sti_county"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return read_live(load_registry(ROOT))  # the source as read live (its catalog now keeps a private store)


def _engine(reg: Registry, site: Site) -> Engine:
    return Engine(registry=reg, lake=Path(tempfile.mkdtemp()), hub=None, fetch_at_run_time=True, getter=site)


# ------------------------------------------------------------------------------------------------ config

AREAS: dict[str, Any] = {"fields": ["area_type", "area_code"], "values": [["S", "0"], ["C", "82"]]}
TEMPLATE = "https://{host}/toy/data/t.asp?T={area_type}&C={area_code}"


@pytest.mark.parametrize(
    ("areas", "match"),
    [
        ({**AREAS, "places": ["Michigan"]}, "one place per value tuple"),
        ({**AREAS, "places": ["Michigan", "michigan"]}, "each place once"),
        ({**AREAS, "places": ["Michigan", " "]}, "1 to 120 characters"),
        ({**AREAS, "places": ["Michigan", "Wayne"], "always": ["Ohio"]}, "always names places"),
        ({**AREAS, "always": ["Michigan"]}, "always names places"),
        # A question naming none of the places would have no page to read.
        ({**AREAS, "places": ["Michigan", "Wayne"]}, "at least one of them in always"),
        # Neither field alone says which page: (26, 163) and (39, 0) would also reach (26, 0) and (39, 163).
        (
            {
                "fields": ["state", "county"],
                "values": [["26", "163"], ["39", "0"], ["26", "0"], ["39", "163"]],
                "places": ["Wayne County, Michigan", "Ohio", "Michigan", "a county in Ohio"],
                "always": ["Michigan"],
            },
            "one field whose value differs on every page",
        ),
    ],
)
def test_declared_page_places_are_checked_at_catalog_load(areas: dict[str, Any], match: str) -> None:
    block = {
        "shape": "table",
        "table_selector": "#TC",
        "pages": {"url_template": TEMPLATE, "parameters": [areas]},
    }
    with pytest.raises(ValidationError, match=match):
        entry("html_table", block)


def test_one_parameter_set_at_most_declares_places() -> None:
    stats = {"fields": ["stat"], "values": [["N"]], "places": ["x"], "always": ["x"]}
    pages = {
        "url_template": TEMPLATE + "&S={stat}",
        "parameters": [{**AREAS, "places": ["Michigan", "Wayne"], "always": ["Michigan"]}, stats],
    }
    with pytest.raises(ValidationError, match="one parameter set at most"):
        entry("html_table", {"shape": "table", "table_selector": "#TC", "pages": pages})


# ------------------------------------------------------------------------------------------------ scope


@pytest.mark.parametrize(
    ("asked", "codes"),
    [
        (["Wayne County, Michigan"], {"0", "82"}),  # the county and, always, Michigan beside it
        (["Wayne County, Michigan", "Michigan"], {"0", "82"}),
        (["wayne county, michigan"], {"0", "82"}),  # compared as the answer compares places
        (["Michigan"], {"0"}),
        (["Kent County, Michigan", "Oakland County, Michigan"], {"0", "41", "63"}),
        (["Ohio"], {"0"}),  # no page of its own: only the comparison pages (coverage skips the read anyway)
    ],
)
def test_the_scope_is_the_asked_places_pages_and_michigans(
    reg: Registry, asked: list[str], codes: set[str]
) -> None:
    scope = page_scope(reg.get(DS), asked, place_match_key)
    assert scope is not None and scope["area_code"] == frozenset(codes)


def test_no_scope_without_places_or_without_declared_pages(reg: Registry) -> None:
    assert page_scope(reg.get(DS), None, place_match_key) is None
    assert page_scope(reg.get(DS), [], place_match_key) is None
    assert page_scope(reg.get("who_gho_tb_incidence"), ["Michigan"], place_match_key) is None


def test_covers() -> None:
    held = {"area_code": frozenset({"0", "82"}), "area_type": frozenset({"S", "C"})}
    assert covers(None, held) and covers(held, held) and not covers(held, None)
    assert covers(held, {"area_code": frozenset({"0"}), "area_type": frozenset({"S"})})
    assert not covers(held, {"area_code": frozenset({"41"}), "area_type": frozenset({"C"})})


def test_asking_sets_the_questions_places_for_its_body_only() -> None:
    @asks_places("location", "other_location")
    def tool(*, location: str, other_location: str | None = None) -> tuple[str, ...] | None:
        return asked_places()

    assert tool(location="Wayne County, Michigan", other_location="Michigan") == (
        "Wayne County, Michigan",
        "Michigan",
    )
    assert tool(location="Michigan") == ("Michigan",)
    assert asked_places() is None
    with asking(["", "  ", None]):
        assert asked_places() is None

    @asks_places("locations")
    def many(*, locations: Any = None) -> tuple[str, ...] | None:
        return asked_places()

    assert many(locations=None) is None
    assert many(locations=["Michigan", None]) == ("Michigan",)  # never the place "None"
    with pytest.raises(TypeError, match="names a place or a list of places"):
        many(locations=26)
    with pytest.raises(TypeError, match="names a place or a list of places"):
        many(locations=["Michigan", 26])


def test_every_tool_that_takes_a_place_records_it_outside_its_paging() -> None:
    """A tool that forgot @asks_places would read every page; one with it inside @paged would check a later page's
    pin outside the question and throw the read away."""
    import inspect

    place_params = {"location", "locations", "other_location"}
    found = []
    for module in (tools, analysis):
        for name, fn in vars(module).items():
            if name.startswith("_") or not inspect.isfunction(fn) or not hasattr(fn, "__wrapped__"):
                continue  # helpers: only decorated tool bodies take a question
            named = place_params & set(inspect.signature(fn).parameters)
            if not named:
                continue
            found.append(name)
            assert set(fn.__dict__.get("asks_places", ())) == named, name
            assert "asks_places" not in inspect.unwrap(fn).__dict__, name
            assert getattr(fn.__wrapped__, "__name__", "") == name and "asks_places" not in vars(
                fn.__wrapped__
            )
    assert {"get_series", "get_rate", "compare_rates", "get_trend", "age_adjust", "check_signal"} <= set(
        found
    )


# ------------------------------------------------------------------------------------------- end to end


def test_a_county_question_reads_four_pages_and_the_analyses_reuse_them(reg: Registry) -> None:
    site = Site(site_pages())
    eng = _engine(reg, site)
    got = tools.get_series(
        reg, eng, condition="Primary and secondary syphilis", locations=["Wayne County, Michigan"],
        year_start=2020, year_end=2024, source_id=DS, fmt="json",
    )  # fmt: skip
    assert isinstance(got, dict) and got.get("rows"), got
    assert sorted(site.calls) == sorted(url(t, c, s) for t, c in (("S", "0"), ("C", "82")) for s in "NR")
    assert {r[0] for r in got["rows"]} == {"Wayne County, Michigan"}
    cmp = analysis.compare_rates(
        reg, eng, condition="Primary and secondary syphilis", location="Wayne County, Michigan", year=2023,
        other_location="Michigan", source_id=DS, fmt="json",
    )  # fmt: skip
    trend = analysis.get_trend(
        reg, eng, condition="Primary and secondary syphilis", location="Wayne County, Michigan",
        year_start=2015, year_end=2024, source_id=DS, fmt="json",
    )  # fmt: skip
    assert len(site.calls) == 4  # the same read: nothing fetched again
    text = json.dumps([cmp, trend])
    assert "ratio (Wayne County, Michigan 2023 / Michigan 2023)" in text
    assert "computed here" in text and "michigan.gov/som/footer/policies" in json.dumps(got)


def _chlamydia(reg: Registry, eng: Engine, *places: str) -> None:
    tools.get_series(reg, eng, condition="Chlamydia", locations=list(places), source_id=DS, fmt="json")


def test_another_countys_question_reads_its_own_pages(reg: Registry) -> None:
    kent = {
        s: page("S", "0", s).replace(b"Michigan Residents", b"Kent County, Michigan Residents") for s in "NR"
    }
    pages_by_url = {**site_pages(), **{url("C", "41", s): kent[s] for s in "NR"}}
    site = Site(pages_by_url)
    eng = _engine(reg, site)
    tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Wayne County, Michigan"], source_id=DS, fmt="json"
    )
    assert len(site.calls) == 4
    tools.get_series(reg, eng, condition="Chlamydia", locations=["Michigan"], source_id=DS, fmt="json")
    assert len(site.calls) == 4  # Michigan's pages are in the read already
    tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Kent County, Michigan"], source_id=DS, fmt="json"
    )
    # Michigan's pages are held already (#658): only Kent's are read, and the read keeps both.
    assert site.calls[4:] == [url("C", "41", s) for s in "NR"]


def test_alternating_counties_read_each_page_once_while_they_fit(reg: Registry) -> None:
    # #658: Wayne, Keweenaw, Wayne reads 6 pages (Michigan, Wayne, Keweenaw), not 12.
    site = Site(site_pages())
    eng = _engine(reg, site)
    for county in ("Wayne", "Keweenaw", "Wayne"):
        got = tools.get_series(
            reg,
            eng,
            condition="Chlamydia",
            locations=[f"{county} County, Michigan"],
            source_id=DS,
            fmt="json",
        )
        assert isinstance(got, dict) and got.get("rows"), got
        assert {r[0] for r in got["rows"]} == {f"{county} County, Michigan"}
    assert sorted(site.calls) == sorted(site_pages())  # each of the six pages once
    held = eng.manifest(DS)
    assert sorted(held.source_urls) == sorted(site_pages()) and len(held.raw_sha256) == 6
    note = next(n for n in held.notes if "holds only the publisher's pages for" in n)
    assert all(p in note for p in ("Michigan", "Wayne County, Michigan", "Keweenaw County, Michigan"))
    both = tools.get_series(
        reg, eng, condition="Chlamydia", source_id=DS, fmt="json",
        locations=["Wayne County, Michigan", "Keweenaw County, Michigan"],
    )  # fmt: skip
    assert isinstance(both, dict) and {r[0] for r in both["rows"]} == {
        "Wayne County, Michigan", "Keweenaw County, Michigan",
    }  # fmt: skip
    assert len(site.calls) == 6  # one read holds both counties


def test_held_pages_are_kept_only_within_live_max_pages(reg: Registry) -> None:
    from health_data_registry.adapters.html_table import template_pages

    ds = reg.get(DS)
    tpl = ds.entry.source.config().pages
    five = [f"{c} County, Michigan" for c in ("Kent", "Oakland", "Macomb", "Genesee", "Ingham")]
    asked = page_scope(ds, five, place_match_key)
    assert asked is not None
    five_pages = [u for u, _v in template_pages(ds.entry, tpl, asked)]
    assert len(five_pages) == tpl.live_max_pages  # Michigan and five counties: as many as one read may hold
    asked_pages = [parse_qs(urlsplit(u).query) for u in five_pages]
    declared = tpl.place_set()
    names = {tuple(v): p for v, p in zip(declared.values, declared.places, strict=True)}
    served = {
        u: page(q["AreaType"][0], q["AreaCode"][0], q["Stat"][0], names[q["AreaType"][0], q["AreaCode"][0]])
        for u, q in zip(five_pages, asked_pages, strict=True)
    }
    site = Site({**served, **site_pages()})
    eng = _engine(reg, site)
    _chlamydia(reg, eng, "Wayne County, Michigan")
    assert len(site.calls) == 4
    tools.get_series(reg, eng, condition="Chlamydia", locations=five, source_id=DS, fmt="json")
    # Wayne's pages with these would be 14: the question's own 12 are read, Michigan's again among them.
    assert sorted(site.calls[4:]) == sorted(five_pages)


def test_page_two_of_a_county_answer_uses_the_same_read(
    reg: Registry, monkeypatch: pytest.MonkeyPatch
) -> None:
    import re

    site = Site(site_pages())
    eng = _engine(reg, site)
    monkeypatch.setenv("HDR_PAGE_CHARS", "30000")  # under the whole answer (about 39,000)
    ask: dict[str, Any] = {"condition": "Chlamydia", "locations": ["Wayne County, Michigan"], "source_id": DS}
    first = tools.get_series(reg, eng, **ask)
    assert isinstance(first, str) and len(site.calls) == 4
    found = re.search(r"Next: get_series\(.*page=(\d+), pin='([^']+)'\)", first)
    assert found, first[:400]
    second = tools.get_series(reg, eng, page=int(found.group(1)), pin=found.group(2), **ask)
    assert isinstance(second, str) and "Page 2 of" in second.splitlines()[0], second[:400]
    assert "changed" not in second.splitlines()[0]
    assert len(site.calls) == 4  # the pin is checked inside the question: nothing evicted or fetched again


def test_a_call_naming_no_place_uses_the_read_held_and_says_what_it_holds(reg: Registry) -> None:
    site = Site(site_pages())
    eng = _engine(reg, site)
    got = tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Wayne County, Michigan"], source_id=DS, fmt="json"
    )
    assert "holds only the publisher's pages for Michigan, Wayne County, Michigan" in json.dumps(got)
    prov = tools.get_provenance(reg, eng, source_id=DS, fmt="json")
    assert len(site.calls) == 4, site.calls  # hard rule 8 for the answer just given, from the same pages
    text = json.dumps(prov)
    assert "refused" not in text and "too_many_pages" not in text
    assert "holds only the publisher's pages for Michigan, Wayne County, Michigan" in text


def test_a_call_naming_no_place_with_nothing_held_says_to_name_places(reg: Registry) -> None:
    site = Site(site_pages())
    eng = _engine(reg, site)
    got = tools.get_provenance(reg, eng, source_id=DS, fmt="json")
    assert site.calls == []
    assert isinstance(got, dict) and got.get("refused") == "too_many_pages", got
    text = json.dumps(got)
    assert "names no place" in text and "naming the places you want" in text
    assert "fewer places" not in text  # a question naming none can't name fewer


def test_too_many_places_for_one_answer_are_refused_in_plain_words(reg: Registry) -> None:
    site = Site(site_pages())
    eng = _engine(reg, site)
    counties = [
        f"{c} County, Michigan" for c in ("Kent", "Oakland", "Macomb", "Genesee", "Ingham", "Washtenaw")
    ]
    got = tools.get_series(reg, eng, condition="Gonorrhea", locations=counties, source_id=DS, fmt="json")
    text = json.dumps(got)
    assert site.calls == []  # refused before any request
    assert "needs 14 pages" in text and "fewer places" in text
    assert "Traceback" not in text and "LiveReadTooLarge" not in text


def test_the_synthetic_places_are_the_catalogs(reg: Registry) -> None:
    from health_data_registry.source_config import HtmlTableConfig

    cfg = reg.get(DS).entry.source.config()
    assert isinstance(cfg, HtmlTableConfig) and cfg.pages is not None
    pset = cfg.pages.place_set()
    assert pset is not None and pset.places is not None
    declared = dict(zip((tuple(v) for v in pset.values), pset.places, strict=True))
    assert all(declared[k] == name for k, name in PLACES.items())
    assert pset.always == ["Michigan"]


def test_the_catalogs_places_are_the_places_the_contract_checks_each_page_against(reg: Registry) -> None:
    """The catalog's places choose the pages a question reads, and the contract's heading rule checks each page's
    heading against its code: the two lists must name the same place for every code (a slip in either would read,
    or pass, another county's page)."""
    import re

    from health_data_registry.source_config import HtmlTableConfig

    ds = reg.get(DS)
    cfg = ds.entry.source.config()
    assert isinstance(cfg, HtmlTableConfig) and cfg.pages is not None
    pset = cfg.pages.place_set()
    assert pset is not None and pset.places is not None
    declared = {tuple(v): p for v, p in zip(pset.values, pset.places, strict=True)}
    quality = ds.contract.raw["schema"][0]["quality"]
    rule = next(q for q in quality if q["id"] == "area_heading_names_the_listed_place")
    checked = {("C", c): p for c, p in re.findall(r"WHEN '(\d+)' THEN '([^']+) Residents'", rule["query"])}
    assert "area_type = 'S' AND area_code = '0' THEN ' by Sex Michigan Residents'" in rule["query"]
    checked[("S", "0")] = "Michigan"
    assert checked == declared


def _wayne_then_keweenaw(reg: Registry, pages_by_url: dict[str, bytes]) -> tuple[Engine, Site]:
    site = Site(pages_by_url)
    eng = _engine(reg, site)
    _chlamydia(reg, eng, "Keweenaw County, Michigan")
    return eng, site


def test_a_column_renamed_between_reads_is_never_merged_into_the_held_pages(reg: Registry) -> None:
    renamed = {
        u: (b.replace(b"> 2024 </th>", b"> 2024p </th>") if "AreaCode=82" in u else b)
        for u, b in site_pages().items()
    }
    eng, _site = _wayne_then_keweenaw(reg, renamed)
    got = tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Wayne County, Michigan"], source_id=DS, fmt="json"
    )
    # Wayne's own pages are one table by themselves, but not the table held: they are read again with their places
    # and refused or checked as one read, never served as an empty cell the publisher printed.
    assert isinstance(got, dict) and not any("suppressed or not published" in str(n) for n in got["notes"])
    assert all(r[got["columns"].index("value")] is not None for r in got["rows"])


def test_an_extended_read_says_the_oldest_time_and_that_places_were_asked_earlier(reg: Registry) -> None:
    eng, _site = _wayne_then_keweenaw(reg, site_pages())
    first = eng.manifest(DS)
    _chlamydia(reg, eng, "Wayne County, Michigan")
    both = eng.manifest(DS)
    assert both.retrieved_at == first.retrieved_at
    assert any("asked about in the last few minutes" in n for n in both.notes)
    alone = tools.get_series(
        reg, _engine(reg, Site(site_pages())), condition="Chlamydia", source_id=DS, fmt="json",
        locations=["Wayne County, Michigan"],
    )  # fmt: skip
    merged = tools.get_series(
        reg, eng, condition="Chlamydia", locations=["Wayne County, Michigan"], source_id=DS, fmt="json"
    )
    assert isinstance(alone, dict) and isinstance(merged, dict)
    cols = [alone["columns"].index(c) for c in ("location", "year", "value", "flag")]
    assert [[r[i] for i in cols] for r in merged["rows"]] == [[r[i] for i in cols] for r in alone["rows"]]


def test_a_read_about_to_expire_is_not_extended(reg: Registry, monkeypatch: pytest.MonkeyPatch) -> None:
    from health_data_registry import live

    eng, site = _wayne_then_keweenaw(reg, site_pages())
    held = eng._live[DS]
    object.__setattr__(held, "fetched", held.fetched - (live.LIVE_TTL_S - 30))  # 30 s left
    asked = len(site.calls)
    _chlamydia(reg, eng, "Wayne County, Michigan")
    assert sorted(site.calls[asked:]) == sorted(
        url(t, c, s) for t, c in (("S", "0"), ("C", "82")) for s in "NR"
    )
