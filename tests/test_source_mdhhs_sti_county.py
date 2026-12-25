"""mdhhs_sti_county (MDHHS STI trend tables, vitalstats.michigan.gov) through the real catalog, read from its own
private store (the maintainer's decision of 11 Dec 2026, #549) with its models run in memory.

Synthetic pages and records only (hard rule 5; michigan.gov's terms forbid copying): the figures are made up, the
layout and labels are MDHHS's (tests/mdhhs_sti_pages.py). Every store here is a temporary folder.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import private, tools
from health_data_registry.adapters import pages, publisher_fields
from health_data_registry.adapters.errors import LayoutError, LiveReadTooLarge
from health_data_registry.adapters.html_table import template_pages
from health_data_registry.query import Engine
from health_data_registry.registry import Registry, load_registry
from health_data_registry.source_config import HtmlTableConfig
from tests.adapters.helpers import Site, fetch_of
from tests.mdhhs_sti_pages import page, site_pages, url

ROOT = Path(__file__).resolve().parents[1]
DS = "mdhhs_sti_county"
FIXTURE = ROOT / "tests/fixtures/transform/raw_records/mdhhs_sti_county/20260108T000000Z-000000000549.ndjson"
WAYNE_AND_MICHIGAN = {"area_type": frozenset({"S", "C"}), "area_code": frozenset({"0", "82"})}


@pytest.fixture(scope="module")
def reg() -> Registry:
    return load_registry(ROOT)


def _engine(reg: Registry, tmp_path: Path) -> Engine:
    """The server's engine over a private store holding the synthetic records, one partition per place, as
    fill-private leaves it."""
    ds = reg.get(DS)
    records = [json.loads(line) for line in FIXTURE.read_text(encoding="utf-8").splitlines()]
    lake = tmp_path / "lake"
    by_place: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in records:
        by_place.setdefault((r["area_type"], r["area_code"]), []).append(r)
    for (kind, code), rows in by_place.items():
        page_url = f"{ds.entry.source.api_url}?AreaCode={code}&AreaType={kind}&ActiveGender=T&Stat=N"
        private.write_records(
            lake, ds, f"{kind.lower()}-{code}", rows, [fetch_of(page_url, f"{kind}{code}".encode())]
        )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def test_the_catalog_names_every_place_and_statistic_and_a_live_read_fits_six_places(reg: Registry) -> None:
    entry = reg.get(DS).entry
    cfg = entry.source.config()
    assert isinstance(cfg, HtmlTableConfig) and cfg.pages is not None
    assert len(template_pages(entry, cfg.pages)) == 168  # Michigan and 83 counties, cases and rates
    assert len(template_pages(entry, cfg.pages, WAYNE_AND_MICHIGAN)) == 4
    assert cfg.pages.live_max_pages == 12
    # The maintainer's decision of 11 Dec 2026: a private store, never published, with its models run in memory.
    assert entry.tier == "private" and entry.private_store and entry.models_in_memory
    assert entry.hosting == "private" and not entry.licence.redistribution


def test_a_live_read_of_every_page_is_refused_before_any_request(reg: Registry) -> None:
    site = Site(site_pages())
    with pytest.raises(LiveReadTooLarge, match="needs 168 pages"):
        list(pages(reg.get(DS).entry, site, live=True))
    assert site.calls == []


def test_a_wayne_and_michigan_read_fetches_four_pages_only(reg: Registry) -> None:
    site = Site(site_pages())
    got = list(pages(reg.get(DS).entry, site, live=True, scope=WAYNE_AND_MICHIGAN))
    assert len(site.calls) == 4 and len(got) == 4
    assert {r["area_name"] for p in got for r in p.records} == {"Michigan", "Wayne County, Michigan"}


def test_wayne_and_michigan_come_back_side_by_side_as_published(reg: Registry, tmp_path: Path) -> None:
    eng = _engine(reg, tmp_path)
    out = tools.get_series(
        reg, eng, condition="Primary and secondary syphilis", locations=["Wayne County, Michigan", "Michigan"],
        year_start=2022, year_end=2024, source_id=DS, fmt="json",
    )  # fmt: skip
    rows = _rows(out)
    places = {r["location"] for r in rows}
    assert places == {
        "Wayne County, Michigan",
        "Michigan",
    }  # Michigan is its own row, never summed from counties
    measures = {(r["location"], r["measure"]) for r in rows}
    assert measures == {(p, m) for p in places for m in ("cases", "rate")}
    assert {r["year"] for r in rows} == {2022, 2023, 2024}
    text = json.dumps(out)
    assert "michigan.gov/som/footer/policies" in text  # the terms go with every answer


def test_a_dash_is_marked_zero_and_an_asterisk_withheld_never_a_number(reg: Registry, tmp_path: Path) -> None:
    eng = _engine(reg, tmp_path)
    eng.manifest(DS)  # a private store is read when first asked for
    con = eng.connect()
    got = con.execute(
        f"""SELECT value_flag, value, value_status FROM "{DS}"
            WHERE place = 'Keweenaw County, Michigan' AND value_flag IS NOT NULL
            GROUP BY ALL ORDER BY value_flag"""
    ).fetchall()
    assert {flag for flag, _v, _s in got} == {"*", "-"}
    assert all(value is None for _f, value, _s in got)  # never 0, never a guessed figure
    meanings = {flag: status for flag, _v, status in got}
    assert "indicates quantity zero" in meanings["-"] and "reliability or precision" in meanings["*"]
    # MDHHS published a zero as a dash: that is a published figure kept as printed, not a withheld one.
    assert meanings["-"].startswith("published as a dash: ") and meanings["*"].startswith("not published: ")


@pytest.mark.parametrize(
    ("locations", "read"),
    [
        (["United States"], False),
        (["Ohio"], False),
        (["Michigan"], True),
        (["Wayne County, Michigan"], True),
        (["Wayne County, Michigan", "Michigan"], True),
    ],
)
def test_only_michigan_questions_read_mdhhs(reg: Registry, locations: list[str], read: bool) -> None:
    """A national or other-state STI question is answered by the CDC sources; MDHHS is not read for it."""
    why = tools.not_read_live(reg.get(DS), locations)
    assert (why is None) is read
    if not read:
        assert "covers Michigan only" in str(why)


def test_the_cdc_sources_still_serve_national_sti_questions(reg: Registry) -> None:
    cdc = reg.get("cdc_sti_annual")
    assert {s.condition for s in cdc.semantic.series} >= {"Chlamydia", "Gonorrhea", "Total syphilis"}
    mdhhs = {s.condition for s in reg.get(DS).semantic.series}
    assert mdhhs == {"Chlamydia", "Gonorrhea", "Primary and secondary syphilis", "All syphilis"}
    assert all(
        s.location_dimension == "place" for s in reg.get(DS).semantic.series
    )  # never a national figure


def test_a_page_naming_another_county_than_its_code_lists_is_not_used(reg: Registry) -> None:
    served = site_pages()
    served[url("C", "82", "N")] = page("C", "42", "N")  # the publisher's codes moved: 82 now serves Keweenaw
    handed_on = []
    with pytest.raises(LayoutError) as e:
        for got in pages(reg.get(DS).entry, Site(served), live=True, scope=WAYNE_AND_MICHIGAN):
            handed_on += got.records
    said = str(e.value)
    assert "Keweenaw County, Michigan" in said and "Wayne County, Michigan" in said
    assert "nothing from this page was used" in said
    assert {r["area_name"] for r in handed_on} <= {"Michigan"}


def test_the_drift_check_refuses_a_first_page_naming_another_place(reg: Registry) -> None:
    served = site_pages()
    served[url("S", "0", "N")] = page("C", "82", "N")
    with pytest.raises(LayoutError, match="page codes have moved"):
        publisher_fields(reg.get(DS).entry, Site(served))


@pytest.mark.parametrize("asked", ["Wayne County", "Wayne County, MI", "wayne county, michigan"])
def test_a_county_asked_in_other_words_reads_its_page(reg: Registry, asked: str) -> None:
    # #656: only Michigan's pages were read, and the answer then said the source reports by state.
    from health_data_registry.live import page_scope
    from health_data_registry.query import place_match_key

    assert page_scope(reg.get(DS), [asked], place_match_key) == page_scope(
        reg.get(DS), ["Wayne County, Michigan"], place_match_key
    )
