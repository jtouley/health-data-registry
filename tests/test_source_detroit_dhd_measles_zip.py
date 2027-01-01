"""The Measles Dashboard's ZIP map as answers read it (all figures made up)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, tools
from health_data_registry.adapters import tableau
from health_data_registry.live import LiveTable, fetch_live, live_provenance, load_live
from health_data_registry.query import QueryRefused
from health_data_registry.registry import Dataset, Registry
from tests.michigan_models_helpers import engine
from tests.tableau_helpers import as_synthetic, boot, col, pane, raw

DS = "detroit_dhd_measles_vaccination"


def zip_row(code: str, printed: str) -> dict[str, Any]:
    return {"view": "Vaccinations", "worksheet": "MMR by Zip", "Zip Code (alias)": code,
            "Measure Names (alias)": "19-35 months (1st dose)", "Measure Values (alias)": printed,
            "period": "2025-2026"}  # fmt: skip


def year_row(year: str, value: str) -> dict[str, Any]:
    return {"view": "Vaccinations", "worksheet": "MMR by Year", "YEAR(Year) (alias)": year,
            "Measure Names (alias)": "MMR (1 dose)", "Measure Values": value}  # fmt: skip


ROWS = [
    zip_row("48201", "61.5%"),
    zip_row("48202", "72.5 %"),
    zip_row("48203", "<5%"),
    year_row("2025", "70"),
]


def answered(catalogue: Registry, tmp_path: Path, condition: str, **kw: Any) -> str:
    eng = engine(catalogue, tmp_path, DS, ROWS)
    got = str(tools.get_series(eng.registry, eng, condition=condition, **kw))
    return "\n".join(line for line in got.splitlines() if not line.startswith("#"))


@pytest.mark.parametrize("condition", ["MMR vaccination coverage", "MMR coverage", "measles vaccination"])
def test_a_zip_code_is_answered_alone(catalogue: Registry, tmp_path: Path, condition: str) -> None:
    said = answered(catalogue, tmp_path, condition, locations=["48201"])
    assert "48201" in said and "61.5" in said and "2025-2026" in said
    assert "48202" not in said


@pytest.mark.parametrize("condition", ["MMR coverage by ZIP code", "MMR vaccination coverage by ZIP code"])
def test_detroit_by_zip_code_answers_every_zip(catalogue: Registry, tmp_path: Path, condition: str) -> None:
    said = answered(catalogue, tmp_path, condition, locations=["Detroit"])
    assert all(code in said for code in ("48201", "48202", "48203"))
    assert "61.5" in said and "72.5" in said and "<5%" in said


def test_the_map_s_period_is_read_from_its_chart_title() -> None:
    title = {"visual": {"visualTitle": {"caption": "MMR Coverage by ZIP Code, 2031-2032"}}}
    assert list(tableau._dashboard_texts({"zones": {"1": title}})) == ["MMR Coverage by ZIP Code, 2031-2032"]


@pytest.mark.parametrize("condition", ["measles", "MMR"])
def test_a_bare_disease_name_never_reads_zip_coverage(
    catalogue: Registry, tmp_path: Path, condition: str
) -> None:
    said = answered(catalogue, tmp_path, condition, locations=["Detroit"])
    assert "48201" not in said and "61.5" not in said


def test_a_marked_zip_code_says_what_the_map_printed(catalogue: Registry, tmp_path: Path) -> None:
    said = answered(catalogue, tmp_path, "MMR coverage", locations=["48203"])
    assert '""<5%""' in said and "cell for this row is empty" not in said
    eng = engine(catalogue, tmp_path / "rate", DS, ROWS)
    rate = str(analysis.get_rate(eng.registry, eng, condition="MMR coverage", year=2025, locations=["48203"]))
    assert "publisher flag '<5%'" in rate and "suppressed or not published (not zero)" not in rate


SHEETS = ("MMR by Age", "Series by Age", "MMR by Year", "MMR by Zip")


def dashboard(printed: list[str]) -> bytes:
    """A made-up Vaccinations tab: the three charts and a ZIP map printing ``printed``, one ZIP code each."""
    n = len(printed)
    codes = [f"4820{i + 1}" for i in range(n)]
    data: dict[str, list[Any]] = {
        "real": [0.7],
        "integer": [2025],
        "cstring": ["MMR (1 dose)", "70.0%", "19-35 months (1st dose)", *codes, *printed],
    }

    def sheet(columns: list[tuple[str, str]], indices: list[tuple[list[int], list[int]]]) -> dict[str, Any]:
        cols = [col(name, kind, [0], [i]) for i, (name, kind) in enumerate(columns)]
        return {"vizDataColumns": cols, "paneColumnsList": [pane(*indices)]}

    chart = sheet([("Measure Names", "cstring"), ("Measure Values", "real")], [([], [-1]), ([0], [-2])])
    year = sheet(
        [("YEAR(Year)", "integer"), ("Measure Names", "cstring"), ("Measure Values", "real")],
        [([0], []), ([], [-1]), ([0], [-2])],
    )
    zips = sheet(  # the real map names each ZIP code twice, which is what makes the row check read it
        [("Zip Code", "cstring"), ("ATTR(Zip Code)", "cstring"), ("Measure Names", "cstring"),
         ("Measure Values", "real")],
        [
            ([], [-(4 + i) for i in range(n)]),
            ([], [-(4 + i) for i in range(n)]),
            ([], [-3] * n),
            ([], [-(4 + n + i) for i in range(n)]),
        ],
    )  # fmt: skip
    sheets = dict(zip(SHEETS, (chart, chart, year, zips), strict=True))
    return boot(sheets, data, titles=("MMR Coverage by ZIP Code, 2025-2026",))


def live(catalogue: Registry, printed: list[str]) -> tuple[LiveTable, Dataset]:
    body = dashboard(printed)
    ds = as_synthetic(catalogue.get(DS), body)
    return fetch_live(ds, lambda url: raw(url, body)), ds


def test_a_map_held_by_the_row_check_is_said_and_the_charts_still_load(catalogue: Registry) -> None:
    table, ds = live(catalogue, ["61.5%", "<10%"])
    notes = " ".join(table.manifest.notes)
    assert "Vaccinations/MMR by Zip table isn't included" in notes and ds.entry.source.landing_url in notes
    con = duckdb.connect(":memory:")
    load_live(con, ds, table.records, provenance=live_provenance(table.manifest))
    got = con.execute(f"SELECT DISTINCT worksheet FROM {ds.id} ORDER BY 1").fetchall()
    assert [w for (w,) in got] == ["MMR by Age", "MMR by Year", "Series by Age"]


def test_a_map_that_reads_as_declared_is_not_held(catalogue: Registry) -> None:
    table, _ds = live(catalogue, ["61.5%", "<5%"])
    assert "isn't included" not in " ".join(table.manifest.notes)
    assert {r["worksheet"] for r in table.records} == set(SHEETS)


def answers(catalogue: Registry, tmp_path: Path, condition: str, place: str) -> list[str]:
    """get_series, get_rate and get_aligned_with_gbd, each asked of a dashboard whose map the row check holds."""
    table, _ds = live(catalogue, ["61.5%", "<10%"])
    eng = engine(catalogue, tmp_path, DS, [])
    eng._live[DS] = table
    asked: dict[str, Any] = {"condition": condition, "locations": [place]}
    said = []
    for ask, extra in (
        (tools.get_series, {}),
        (analysis.get_rate, {"year": 2025}),
        (tools.get_aligned_with_gbd, {}),
    ):
        try:
            said.append(str(ask(eng.registry, eng, **asked, **extra)))
        except QueryRefused as e:
            said.append(str(e))
    return said


@pytest.mark.parametrize(
    ("condition", "place"), [("MMR coverage", "48201"), ("MMR coverage by ZIP code", "Detroit")]
)
def test_a_held_map_is_said_when_a_zip_question_gets_no_row(
    catalogue: Registry, tmp_path: Path, condition: str, place: str
) -> None:
    link = catalogue.get(DS).entry.source.landing_url
    for said in answers(catalogue, tmp_path, condition, place):
        assert "Vaccinations/MMR by Zip table isn't included here" in said and link in said, said
        assert said.count("table isn't included here") == 1, said


@pytest.mark.parametrize("asked", [["48201"], ["48201", "48202"]])
def test_a_zip_code_given_as_the_place_of_a_by_zip_question_gets_its_row(
    catalogue: Registry, tmp_path: Path, asked: list[str]
) -> None:
    said = answered(catalogue, tmp_path, "MMR coverage by ZIP code", locations=asked)
    assert [r.split(",")[0] for r in said.splitlines()[1:] if r] == asked
    eng = engine(catalogue, tmp_path / "rate", DS, ROWS)
    rate = str(
        analysis.get_rate(
            eng.registry, eng, condition="MMR coverage by ZIP code", year=2025, locations=asked[:1]
        )
    )
    assert "61.5" in rate and "72.5" not in rate
