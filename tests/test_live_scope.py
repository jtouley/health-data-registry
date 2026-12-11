"""A live read fetches only the pages its question's places need (#593): declared page places, the scope built from
a question, the in-memory read reused only when it holds those pages, and the tools that record their places.

Synthetic pages only (tests/mdhhs_sti_pages.py); nothing is fetched from a publisher.
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from health_data_registry import analysis, tools
from health_data_registry.live import asked_places, asking, asks_places, covers, page_scope
from health_data_registry.query import Engine, place_match_key
from health_data_registry.registry import Registry, load_registry
from tests.adapters.helpers import Site, entry
from tests.mdhhs_sti_pages import PLACES, page, site_pages, url

ROOT = Path(__file__).resolve().parents[1]
DS = "mdhhs_sti_county"


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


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
    stats = {"fields": ["stat"], "values": [["N"]], "places": ["x"]}
    pages = {
        "url_template": TEMPLATE + "&S={stat}",
        "parameters": [{**AREAS, "places": ["Michigan", "Wayne"]}, stats],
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
        other_location="Michigan", fmt="json",
    )  # fmt: skip
    trend = analysis.get_trend(
        reg, eng, condition="Primary and secondary syphilis", location="Wayne County, Michigan",
        year_start=2015, year_end=2024, fmt="json",
    )  # fmt: skip
    assert len(site.calls) == 4  # the same read: nothing fetched again
    text = json.dumps([cmp, trend])
    assert "ratio (Wayne County, Michigan 2023 / Michigan 2023)" in text
    assert "computed here" in text and "michigan.gov/som/footer/policies" in json.dumps(got)


def test_another_countys_question_reads_its_own_pages(reg: Registry) -> None:
    pages_by_url = {
        **site_pages(),
        url("C", "41", "N"): page("S", "0", "N"),
        url("C", "41", "R"): page("S", "0", "R"),
    }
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
    assert set(site.calls[4:]) == {url(t, c, s) for t, c in (("S", "0"), ("C", "41")) for s in "NR"}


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
