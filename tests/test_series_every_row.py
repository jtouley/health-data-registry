"""get_series returns every row the publisher sent, with what the publisher prints beside it (ADR 0018).

The MCP tests of 2 Dec 2026 found rows a physician could not reach: SchoolVaxView's medical exemption and its
1-dose and up-to-date varicella rows (named series that pinned one dose), NCHS's sex and race rows and RESP-NET's
sex, age, cumulative and age-adjusted rates (series pinned to one group, and a hard-coded refusal of any sex),
iSA by sex, NSSP's county rows; and rows that lost what the publisher printed beside them: CDC's '<' footnote, the
survey type, NCHS's provisional mark, the tests behind a percent, CDC's trend and level.

The general tests run over every semantic model; the rest use synthetic rows (hard rule 5) laid out like each
publisher's, through the real catalog, contracts and models.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from health_data_registry import tools
from health_data_registry.query import Engine
from health_data_registry.registry import (
    Dataset,
    Registry,
    RegistryError,
    _check_every_row_and_column_shown,
    condition_dimension,
    filter_pins,
    load_registry,
)
from health_data_registry.store import build_snapshot, write_ndjson
from tests.conftest import raw_fetch

ROOT = Path(__file__).resolve().parents[1]
REG = load_registry(ROOT)


def _served(ds: Dataset) -> bool:
    return bool(ds.semantic.series or ds.semantic.generic_series)


# ------------------------------------------------------------------------------------------ every semantic model


@pytest.mark.parametrize("ds", [d for d in REG if _served(d)], ids=lambda d: d.id)
def test_no_named_series_hides_rows_the_publisher_sent(ds: Dataset) -> None:
    """A named series answers before the generic one, so it may pin only its condition: any other pin (one dose,
    one age group, one sex) would leave that condition's other rows unreachable. Every other group is a subgroup."""
    cond = condition_dimension(ds.entry, ds.semantic)
    pinned = {d for s in ds.semantic.series for d in s.filters}
    assert len(pinned) <= 1 and (cond is None or pinned <= {cond}), pinned
    for g in ds.semantic.generic_series:
        assert not g.filters, g.filters


@pytest.mark.parametrize("ds", [d for d in REG if _served(d)], ids=lambda d: d.id)
def test_a_group_a_series_metric_fixes_is_reachable_through_another_reading(ds: Dataset) -> None:
    """A dimension a series' metric fixes by its own filters (all ages, the Total row) is left free, or fixed
    otherwise, by another reading of the same source (a subgroup metric, another series), so its other values are
    reachable too."""
    sem = ds.semantic
    cond = condition_dimension(ds.entry, sem)
    readings = {s.metric for s in [*sem.series, *(g.bind("x", cond) for g in sem.generic_series)]}
    readings |= {
        s.subgroups.metric for s in [*sem.series, *sem.generic_series] if s.subgroups and s.subgroups.metric
    }
    pins = {m: filter_pins(sem.metric(m).filters, sem.dimensions) for m in readings}
    for d in set().union(*pins.values()) - {cond}:
        texts = {tuple(sem.metric(m).filters) for m in readings if d in pins[m]}
        free = any(d not in pins[m] for m in readings)
        assert free or len(texts) > 1, f"{ds.id}: every reading fixes {d} to one value"


def test_a_named_series_that_pins_one_dose_is_refused() -> None:
    ds = REG.get("cdc_schoolvaxview_kindergarten")
    s = ds.semantic.series[0]
    bad = ds.semantic.model_copy(
        update={
            "series": [
                s.model_copy(update={"filters": {**s.filters, "dose": "2 Doses (or disease history)"}})
            ]
        }
    )
    with pytest.raises(RegistryError, match="would hide that condition's other rows"):
        _check_every_row_and_column_shown(ds.entry, ds.contract, bad)


def test_a_column_that_never_reaches_a_row_is_refused() -> None:
    ds = REG.get("cdc_schoolvaxview_kindergarten")
    bad = ds.semantic.model_copy(
        update={"row_details": [d for d in ds.semantic.row_details if d.column != "foot_notes"]}
    )
    with pytest.raises(RegistryError, match="foot_notes never reaches an answer row"):
        _check_every_row_and_column_shown(ds.entry, ds.contract, bad)


# --------------------------------------------------------------------------------------------- synthetic lakes


def _engine(tmp_path: Path, ds_id: str, url: str, records: list[dict[str, Any]]) -> tuple[Registry, Engine]:
    reg = load_registry(ROOT)
    lake = tmp_path / "lake"
    lake.mkdir()
    f = tmp_path / "rows.ndjson"
    write_ndjson(f, records)
    build_snapshot(lake, reg.get(ds_id), [raw_fetch(url, records)], [f])
    return reg, Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _rows(out: Any) -> list[dict[str, Any]]:
    assert isinstance(out, dict) and "rows" in out, out
    return [dict(zip(out["columns"], r, strict=True)) for r in out["rows"]]


def _notes(out: Any) -> str:
    return "\n".join(out.get("notes", []))


def svv(place: str, year: str, vaccine: str, estimate: str, dose: str = "", **extra: str) -> dict[str, str]:
    return {"vaccine": vaccine, "dose": dose, "geography_type": "States", "geography": place, "year_season": year,
            "coverage_estimate": estimate, "survey_type": "Census", "percent_surveyed": "100",
            "population_sample_size": "36000", **extra}  # fmt: skip


SVV = [
    svv("Arkansas", "2024-25", "Exemption", "3.6", "Any Exemption", number_of_exemptions="1300"),
    svv("Arkansas", "2024-25", "Exemption", "3.5", "Non-Medical Exemption", number_of_exemptions="1280"),
    svv("Arkansas", "2024-25", "Exemption", "0.1", "Medical Exemption", number_of_exemptions="13", foot_notes="<"),
    svv("Arkansas", "2022-23", "Varicella", "91.1", "2 Doses (or disease history)"),
    svv("Arkansas", "2022-23", "Varicella", "NReq", "1 Dose (or disease history)"),
    svv("Arkansas", "2022-23", "Varicella", "92.0", "UTD (or disease history)",
        survey_type="Stratified 2-stage cluster sample"),
]  # fmt: skip


@pytest.fixture
def schoolvax(tmp_path: Path) -> tuple[Registry, Engine]:
    return _engine(
        tmp_path, "cdc_schoolvaxview_kindergarten", "https://data.cdc.gov/resource/ijqb-a7ye.json", SVV
    )


def test_every_exemption_row_comes_back_with_its_footnote_and_cdcs_key(
    schoolvax: tuple[Registry, Engine],
) -> None:
    """hepvax Q16: get_series("Exemption", Arkansas, 2024) returned Any and Non-Medical only."""
    reg, eng = schoolvax
    out = tools.get_series(reg, eng, condition="Exemption", locations=["Arkansas"], year_start=2024, year_end=2024,
                           fmt="json")  # fmt: skip
    rows = {r["breakdown"]: r for r in _rows(out)}
    assert set(rows) == {"dose: Any Exemption", "dose: Non-Medical Exemption", "dose: Medical Exemption"}
    medical = rows["dose: Medical Exemption"]
    assert medical["value"] == 0.1
    assert "CDC footnote: <" in medical["details"] and "exemptions reported: 13" in medical["details"]
    # CDC's own key, quoted from the contract, so 0.1 reads as "less than 0.1%".
    assert "< Indicates the number of children with an exemption is less than 0.1%" in _notes(out)


def test_every_varicella_dose_comes_back_with_cdcs_code_and_survey_type(
    schoolvax: tuple[Registry, Engine],
) -> None:
    """hepvax Q17: only the 2-dose row came back; the 1-dose row (NReq) and the UTD row were dropped."""
    reg, eng = schoolvax
    out = tools.get_series(reg, eng, condition="Varicella", locations=["Arkansas"], year_start=2022, year_end=2022,
                           fmt="json")  # fmt: skip
    rows = {r["breakdown"]: r for r in _rows(out)}
    assert len(rows) == 3, rows
    one = rows["dose: 1 Dose (or disease history)"]
    assert one["value"] is None and "CDC's code in place of a number: NReq" in one["details"]
    assert "not required by a state for school entry" in _notes(out)
    utd = rows["dose: UTD (or disease history)"]
    assert "survey type: Stratified 2-stage cluster sample" in utd["details"]
    assert "Rows cover" not in _notes(out)  # one condition label, not "3 different condition labels"


def test_one_dose_can_be_asked_for(schoolvax: tuple[Registry, Engine]) -> None:
    reg, eng = schoolvax
    out = tools.get_series(reg, eng, condition="Exemption", locations=["Arkansas"], subgroups=["Medical Exemption"],
                           fmt="json")  # fmt: skip
    assert [r["value"] for r in _rows(out)] == [0.1]


NCHS_NOTE = (
    "One or more data cells have counts between 1-9 and have been suppressed in accordance with NCHS "
    "confidentiality standards."
)


def nchs(kind: str, group: str, pct: str, provisional: str | None = None) -> dict[str, str]:
    row = {"data_as_of": "2026-01-07T00:00:00.000", "start_date": "2025-12-28T00:00:00.000",
           "end_date": "2026-01-03T00:00:00.000", "year": "2025", "month": "12", "mmwr_week": "53",
           "weekending_date": "2026-01-03T00:00:00.000", "state": "United States", "demographic_type": kind,
           "demographic_values": group, "pathogen": "COVID-19", "total_deaths": "40000.0", "deaths": "800.0",
           "percent_deaths": pct}  # fmt: skip
    return row if provisional is None else {**row, "provisional": provisional}


NCHS = [
    nchs("Age Group", "65+ years", "2.0", "(provisional)"),
    nchs("Age Group", "18-64 years", "1.0", "(provisional)"),
    nchs("Sex", "Female", "1.5", "(provisional)"),
    nchs("Sex", "Male", "1.7"),
    {
        **{
            k: v
            for k, v in nchs("Race/Ethnicity", "Hispanic", "").items()
            if k not in ("deaths", "percent_deaths")
        },
        "suppressed": NCHS_NOTE,
    },
]


@pytest.fixture
def deaths(tmp_path: Path) -> tuple[Registry, Engine]:
    return _engine(tmp_path, "nchs_resp_deaths_pct", "https://data.cdc.gov/resource/53g5-jf7x.json", NCHS)


def test_nchs_rows_carry_the_provisional_mark(deaths: tuple[Registry, Engine]) -> None:
    """resp Q15: every 2025-26 row said "the publisher marks no provisional or final status"."""
    reg, eng = deaths
    every = _rows(tools.get_series(reg, eng, condition="COVID-19 deaths", fmt="json"))
    assert {r["breakdown"] for r in every} == {"group kind: Age Group; group: 65+ years",
                                               "group kind: Age Group; group: 18-64 years"}  # fmt: skip
    # The percents, the deaths and the deaths from all causes all carry NCHS's provisional mark.
    assert all(r["period_status"] == "the publisher marks this row (provisional)" for r in every)
    rows = [r for r in every if r["measure"] == "percent"]
    assert all("deaths involving the cause: 800" in r["details"] for r in rows)


def test_nchs_sex_rows_are_reachable(deaths: tuple[Registry, Engine]) -> None:
    """resp Q5: "None of the loaded sources split this by sex yet", though NCHS publishes Female and Male."""
    reg, eng = deaths
    out = tools.get_series(reg, eng, condition="COVID-19 deaths", sex="Female", fmt="json")
    rows = [r for r in _rows(out) if r["measure"] == "percent"]
    assert [(r["value"], r["breakdown"]) for r in rows] == [(1.5, "group kind: Sex; group: Female")]
    male = _rows(tools.get_series(reg, eng, condition="COVID-19 deaths", sex="Male", fmt="json"))
    assert male[0]["period_status"].startswith("not marked provisional")


def respnet(sex: str, data_type: str, rate_type: str, estimate: str, age: str = "Overall") -> dict[str, str]:
    return {"surveillance_network": "FluSurv-NET", "season": "2024-25", "date_type": "Week Ending Date",
            "date": "2025-01-04T00:00:00.000", "age_category": age, "race": "All", "sex": sex, "state": "Michigan",
            "data_type": data_type, "estimate_type": "Rate per 100,000", "rate_type": rate_type,
            "estimate": estimate}  # fmt: skip


RESPNET = [
    respnet("All", "Weekly Rate", "Observed", "5.0"),
    respnet("All", "Cumulative Rate", "Observed", "40.0"),
    respnet("All", "Weekly Rate", "Age-Adjusted", "4.6"),
    respnet("Female", "Weekly Rate", "Observed", "5.3"),
    respnet("All", "Weekly Rate", "Observed", "30.1", age="65+ yr"),
]


@pytest.fixture
def hosp(tmp_path: Path) -> tuple[Registry, Engine]:
    return _engine(tmp_path, "cdc_respnet", "https://data.cdc.gov/resource/kvib-3txy.json", RESPNET)


def test_respnet_rows_say_which_rate_they_are(hosp: tuple[Registry, Engine]) -> None:
    """resp problem 6: rows never said weekly or cumulative, observed or age-adjusted."""
    reg, eng = hosp
    out = tools.get_series(
        reg, eng, condition="Influenza hospitalisations", locations=["Michigan"], fmt="json"
    )
    rows = _rows(out)
    assert [r["value"] for r in rows] == [5.0]
    assert "estimate kind: Weekly Rate; rate method: Observed; age group: Overall" in rows[0]["breakdown"]
    assert "Cumulative Rate" in _notes(out) and "Age-Adjusted" in _notes(out)


@pytest.mark.parametrize(
    ("ask", "value"),
    [({"sex": "Female"}, 5.3), ({"age_group": "65+"}, 30.1), ({"subgroups": ["Age-Adjusted"]}, 4.6),
     ({"subgroups": ["Cumulative Rate"]}, 40.0)],
)  # fmt: skip
def test_respnet_groups_and_rates_are_reachable(
    hosp: tuple[Registry, Engine], ask: dict[str, Any], value: float
) -> None:
    reg, eng = hosp
    rows = _rows(tools.get_series(reg, eng, condition="Influenza hospitalisations", locations=["Michigan"],
                                  fmt="json", **ask))  # fmt: skip
    assert [r["value"] for r in rows] == [value]


def test_a_group_no_source_publishes_says_so(hosp: tuple[Registry, Engine]) -> None:
    reg, eng = hosp
    out = tools.get_series(reg, eng, condition="Influenza hospitalisations", sex="Intersex", fmt="json")
    assert out.get("refused") == "no_such_group", out


def ed(geo: str, county: str, source: str, covid: str) -> dict[str, str]:
    hsa = "All" if county == "All" else "Detroit (Wayne), MI"
    return {"week_end": "2026-11-21T00:00:00.000", "geography": geo, "county": county, "fips": "26163",
            "trend_source": source, "hsa": hsa, "hsa_counties": "All" if county == "All" else "Wayne",
            "hsa_nci_id": "All" if county == "All" else "382", "percent_visits_covid": covid,
            "percent_visits_influenza": "1.0", "percent_visits_rsv": "0.5", "percent_visits_combined": "2.0",
            "percent_visits_smoothed": "1.5", "percent_visits_smoothed_covid": "0.5", "percent_visits_smoothed_1": "1.0",
            "percent_visits_smoothed_rsv": "0.4", "ed_trends_covid": "Increasing", "ed_trends_influenza": "Decreasing",
            "ed_trends_rsv": "No Change", "ed_covid_level": "Low", "ed_flu_level": "Low", "ed_rsv_level": "Low",
            "buildnumber": "2026-11-25"}  # fmt: skip


@pytest.fixture
def edvisits(tmp_path: Path) -> tuple[Registry, Engine]:
    recs = [ed("Michigan", "All", "State", "0.40"), ed("Michigan", "Wayne", "HSA", "0.52")]
    return _engine(tmp_path, "cdc_nssp_ed_trajectories", "https://data.cdc.gov/resource/rdmq-nq56.json", recs)


def test_ed_rows_carry_cdcs_trend_and_level(edvisits: tuple[Registry, Engine]) -> None:
    reg, eng = edvisits
    out = tools.get_series(reg, eng, condition="COVID-19 percent of emergency department visits (NSSP)",
                           locations=["Michigan"], fmt="json")  # fmt: skip
    rows = _rows(out)
    assert [r["value"] for r in rows] == [0.40]
    assert (
        "CDC's trend: Increasing" in rows[0]["details"] and "CDC's activity level: Low" in rows[0]["details"]
    )


def test_a_county_inside_its_state_reads_the_county_rows(edvisits: tuple[Registry, Engine]) -> None:
    """resp Q14: "reports by state, not by county or city", though the table has Wayne's row."""
    reg, eng = edvisits
    out = tools.get_series(reg, eng, condition="COVID-19 percent of emergency department visits (NSSP)",
                           locations=["Wayne County, Michigan"], fmt="json")  # fmt: skip
    rows = _rows(out)
    assert [r["value"] for r in rows] == [0.52]
    assert "county: Wayne" in rows[0]["breakdown"]


@pytest.fixture
def labs(tmp_path: Path) -> tuple[Registry, Engine]:
    recs = [{"pathogen": "Influenza", "mmwr_week_start": "2026-11-15T00:00:00.000",
             "mmwr_week_end": "2026-11-21T00:00:00.000", "geography_type": "state", "geography_value": "TX",
             "test_count": "202.0", "positive_count": "35.0", "percent_pos": "17.3"}]  # fmt: skip
    return _engine(tmp_path, "cdc_nssp_lab_positivity", "https://data.cdc.gov/resource/jqxy-cyu2.json", recs)


def test_a_percent_positive_carries_the_tests_behind_it(labs: tuple[Registry, Engine]) -> None:
    reg, eng = labs
    out = tools.get_series(reg, eng, condition="Influenza percent of tests positive (NSSP commercial laboratories, "
                           "by state)", locations=["Texas"], fmt="json")  # fmt: skip
    rows = _rows(out)
    assert rows[0]["value"] == 17.3 and rows[0]["details"] == "tests: 202; positive tests: 35"
    # The data URL fetched is named, beside the publisher's page.
    assert "data from https://data.cdc.gov/resource/jqxy-cyu2.json" in _notes(out)


@pytest.fixture
def isa(tmp_path: Path) -> tuple[Registry, Engine]:
    def row(topic: str, viewby: str, series: str, value: str) -> dict[str, str]:
        return {"yearname": "2021", "topic": topic, "viewby": viewby, "series": series, "value": value}

    recs = [row("Case rates", "All cases", "All cases", "19.0"), row("Case rates", "Sex", "Female", "15.0"),
            row("Case rates", "Sex", "Male", "23.0"), row("Death rates", "All cases", "All cases", "3.2")]  # fmt: skip
    return _engine(tmp_path, "cdc_haicviz_isa", "https://data.cdc.gov/resource/ssz5-s49e.json", recs)


def test_isa_by_sex(isa: tuple[Registry, Engine]) -> None:
    """hai problem 4: "None of the loaded sources split this by sex yet", though iSA publishes female and male."""
    reg, eng = isa
    out = tools.get_series(reg, eng, condition="Invasive Staphylococcus aureus", sex="Female", fmt="json")
    rows = [r for r in _rows(out) if r["value"] is not None]
    assert [(r["value"], r["breakdown"]) for r in rows] == [(15.0, "view: Sex; stratum: Female")]
    every = _rows(tools.get_series(reg, eng, condition="Invasive Staphylococcus aureus", subgroups=["each"],
                                   measure="rate", fmt="json"))  # fmt: skip
    assert {r["value"] for r in every} >= {15.0, 23.0}


@pytest.fixture
def nndss(tmp_path: Path) -> tuple[Registry, Engine]:
    def row(week: str, m1: str, m2: str) -> dict[str, Any]:
        return {"states": "MICHIGAN", "year": "2026", "week": week, "label": "Legionellosis", "m1": m1,
                "m1_flag": None, "m2": m2, "m2_flag": None, "m3": "300", "m3_flag": None, "m4": "280",
                "m4_flag": None, "location1": "MICHIGAN", "location2": None, "sort_order": "1"}  # fmt: skip

    recs = [
        row("46", "3", "180"),
        row("47", "5", "185"),
        {**row("45", "", "177"), "m1": None, "m1_flag": "-"},
    ]
    return _engine(tmp_path, "cdc_nndss_weekly", "https://data.cdc.gov/resource/x9gk-5huc.json", recs)


def test_one_week_is_reachable_without_query_sql(nndss: tuple[Registry, Engine]) -> None:
    """dev-eval q-dcee4aa9: get_series gave only annual running totals, so the latest week needed query_sql."""
    reg, eng = nndss
    rows = _rows(tools.get_series(reg, eng, condition="Legionellosis", locations=["Michigan"], grain="week",
                                  fmt="json"))  # fmt: skip
    weekly = {r["breakdown"]: r["value"] for r in rows if r["breakdown"].startswith("mmwr week")}
    assert weekly == {"mmwr week: 45": None, "mmwr week: 46": 3, "mmwr week: 47": 5}
    flagged = next(r for r in rows if r["breakdown"] == "mmwr week: 45")
    assert flagged["flag"] == "-"  # CDC's code kept beside the empty count, never a 0


# ------------------------------------------------------------------ declarations the every-row rules read


def test_a_text_mark_needs_one_group_on_a_text_column() -> None:
    from health_data_registry.registry import RegistryError, parse_contract

    doc = REG.get("who_gho_hiv_incidence").contract.raw
    for bad in ("^\\s*[<>]", "(<)(>)", "(["):
        broken = _with_mark(doc, bad)
        with pytest.raises(RegistryError, match="textMark is a regular expression with exactly one group"):
            parse_contract(broken, expected_id="who_gho_hiv_incidence")
    assert parse_contract(_with_mark(doc, "^\\s*([<>])"), expected_id="who_gho_hiv_incidence")


def _with_mark(doc: Any, pattern: str) -> Any:
    import copy

    out = copy.deepcopy(doc)
    (col,) = [c for c in out["schema"][0]["properties"] if c["name"] == "value_mark"]
    for p in col["customProperties"]:
        if p["property"] == "textMark":
            p["value"] = pattern
    return out


def test_a_half_width_must_be_a_half_width_measure_on_the_same_scale() -> None:
    ds = REG.get("cdc_covid_adult_coverage")
    sem = ds.semantic.model_dump()
    sem["measures"] = [
        {**m, "kind": "estimate"} if m["name"] == "coverage_half_width" else m for m in sem["measures"]
    ]
    with pytest.raises(ValueError, match="is a estimate, not a half_width"):
        type(ds.semantic).model_validate(sem)
    sem = ds.semantic.model_dump()
    sem["measures"] = [
        {**m, "unit": "per 1000"} if m["name"] == "coverage_half_width" else m for m in sem["measures"]
    ]
    with pytest.raises(ValueError, match="is in 'per 1000'"):
        type(ds.semantic).model_validate(sem)


def test_a_summed_count_has_groups_only_where_each_group_is_its_own_cases() -> None:
    ds = REG.get("cdc_lyme_county")
    sem = ds.semantic.model_dump()
    sem["dimensions"] = [{**d, "non_additive": True, "non_additive_reason": "x"} if d["name"] == "sex" else d
                         for d in sem["dimensions"]]  # fmt: skip
    with pytest.raises(ValueError, match="when every group dimension is additive"):
        type(ds.semantic).model_validate(sem)
    sem = ds.semantic.model_dump()
    sem["series"][0]["subgroups"]["defaults"] = {"sex": "Female"}
    with pytest.raises(ValueError, match="when every group dimension is additive"):
        type(ds.semantic).model_validate(sem)
