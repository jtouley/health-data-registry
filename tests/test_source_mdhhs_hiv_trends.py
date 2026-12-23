"""MDHHS's HIV Trends Report tables (mdhhs_hiv_trends, and the edition before it) through the real catalog and tools,
read from a private store of made-up rows in the report's layout (hard rule 5; the terms forbid copying).

The previous edition's made-up counts are twice the newer one's, so an answer that mixed the two would show.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import duckdb
import pytest

from health_data_registry import analysis, private, tools
from health_data_registry.adapters.extensions.label_columns import Args
from health_data_registry.live import load_live
from health_data_registry.query import Engine
from health_data_registry.registry import load_registry
from tests.adapters.helpers import fetch_of

ROOT = Path(__file__).resolve().parents[1]
NEW, OLD = "mdhhs_hiv_trends", "mdhhs_hiv_trends_2015_2024"
JURISDICTION = "Detroit Health Department jurisdiction"


def _records(source: str) -> list[dict[str, Any]]:
    (path,) = (ROOT / "tests/fixtures/transform/raw_records" / source).glob("*.ndjson")
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


@pytest.fixture(scope="module")
def both_editions(tmp_path_factory: pytest.TempPathFactory) -> Engine:
    """The server's engine over a private store holding both editions, as two fills leave it."""
    reg = load_registry(ROOT)
    lake = tmp_path_factory.mktemp("lake")
    for source in (NEW, OLD):
        records = _records(source)
        private.write_records(
            lake, reg.get(source), "all", records, [fetch_of(records[0]["document_url"], source.encode())]
        )
    return Engine(registry=reg, lake=lake, hub=None, fetch_at_run_time=False)


def _series(eng: Engine, *, year: int = 2024, source: str | None = NEW, **asked: Any) -> list[dict[str, Any]]:
    """get_series' rows for one year, by column name; HIV in the newer edition unless asked otherwise."""
    question = {"condition": "HIV", "year_start": year, "year_end": year, "source_id": source} | asked
    match tools.get_series(eng.registry, eng, fmt="json", **question):
        case {"columns": columns, "rows": rows}:
            return [dict(zip(columns, row, strict=True)) for row in rows]
        case other:
            raise AssertionError(other)


def _values(rows: list[dict[str, Any]]) -> dict[tuple[str, str], float]:
    return {(r["location"], r["measure"]): r["value"] for r in rows}


@pytest.mark.parametrize("source", [NEW, OLD])
def test_every_rule_runs_and_passes_where_the_tables_add_up(both_editions: Engine, source: str) -> None:
    con = duckdb.connect(":memory:")
    quality = load_live(
        con, both_editions.registry.get(source), _records(source), provenance=("test", "x")
    ).quality
    assert not quality.rule_errors and not quality.never_ran
    assert [r for r in quality.results if r.get("status") != "pass"] == []


def test_a_table_that_does_not_add_up_is_named_by_its_rule(both_editions: Engine) -> None:
    records = _records(NEW)
    row = next(
        r
        for r in records
        if (r["row_label"], r["measure"], r["section"]) == ("Male", "count", "Sex at birth")
    )
    row["cell_text"] = "1"
    quality = load_live(
        duckdb.connect(":memory:"), both_editions.registry.get(NEW), records, provenance=("test", "x")
    ).quality
    failed = {r["test"] for r in quality.results if r.get("status") != "pass"}
    assert "sexes_add_to_total" in failed and "ages_add_to_total" not in failed


@pytest.mark.parametrize("source", [NEW, OLD])
def test_every_label_rule_reads_a_row_of_the_fixtures(both_editions: Engine, source: str) -> None:
    """A rule whose pattern stopped matching would fail silently: a warning gone, a group read as everyone."""
    (step,) = (
        e for e in both_editions.registry.get(source).entry.source.extensions if e.name == "label_columns"
    )
    unread = set()
    for column, rules in Args.model_validate(step.args).columns.items():
        first = {
            next(
                (
                    i
                    for i, rule in enumerate(rules)
                    if all(re.fullmatch(p, r[f] or "") for f, p in rule.when.items())
                ),
                None,
            )
            for r in _records(source)
        }
        unread |= {(column, i) for i in range(len(rules)) if i not in first}
    assert unread == {("figure_note", 0)}  # the rate printed as zero: the next test


def _mart(eng: Engine, source: str, records: list[dict[str, Any]], where: str) -> list[tuple[Any, ...]]:
    con = duckdb.connect(":memory:")
    load_live(con, eng.registry.get(source), records, provenance=("test", "x"))
    return con.execute(
        f"SELECT DISTINCT place, population_group, transmission, sex, year, figure_note FROM {source} "
        f"WHERE {where} ORDER BY ALL"
    ).fetchall()


@pytest.mark.parametrize(("source", "year"), [(NEW, "2017"), (OLD, "2016")])
def test_a_rate_printed_as_zero_beside_a_count_says_so(both_editions: Engine, source: str, year: str) -> None:
    records = _records(source)
    row = next(r for r in records if (r["row_label"], r["measure"]) == ("White overall", "rate"))
    row |= {"column_header": year, "cell_text": "0.0"}
    ((*_, note),) = _mart(both_editions, source, records, f"year = {year}")
    assert "the rate is printed as zero" in note


def test_the_rows_to_check_before_use_carry_their_warning_and_group(both_editions: Engine) -> None:
    records = _records(NEW)
    prison = _mart(both_editions, NEW, records, "population_group = 'Prison'")
    assert {p for p, *_ in prison} == {
        "Michigan", "Detroit metro area (six counties)", JURISDICTION
    }  # fmt: skip
    metro = _mart(both_editions, NEW, records, "transmission <> 'All' AND place LIKE 'Detroit metro%'")
    assert {(t, s) for _, _, t, s, *_ in metro} == {
        (t, "All") for t in ("Sex with men", "Injecting drugs", "Unknown risk")
    }
    for *_, year, note in [*prison, *metro]:
        assert note.startswith("check before use: ") and "out of date by one year" in note
        assert ("left 2020 out" in note) == (year == 2020)
    swapped = _mart(both_editions, NEW, records, f"age_group LIKE '20-39,%' AND place = '{JURISDICTION}'")
    assert swapped and all("look swapped" in note for *_, note in swapped)
    held = _mart(both_editions, NEW, records, "population_group LIKE '%ncarcerated'")
    assert {g for _, g, *_ in held} == {"Incarcerated", "Not incarcerated"}
    # The earlier edition is the one those rows were compared with, so its own carry no such warning.
    earlier = _mart(both_editions, OLD, _records(OLD), "figure_note LIKE 'check before use%'")
    assert earlier == []


def test_detroit_is_answered_with_its_count_and_mdhhs_own_rate(both_editions: Engine) -> None:
    assert _values(_series(both_editions, locations=["Detroit"])) == {
        ("Detroit", "cases"): 340,
        ("Detroit", "rate"): 53.1,
    }


def test_the_city_and_the_health_department_s_area_are_never_one_place(both_editions: Engine) -> None:
    got = _values(_series(both_editions, locations=["Detroit LHD", "Detroit"], measure="cases"))
    assert got == {("Detroit", "cases"): 340, (JURISDICTION, "cases"): 360}


def test_the_jurisdiction_s_age_groups_are_read_one_at_a_time(both_editions: Engine) -> None:
    groups = {"Under 20": 20, "20-39, Black/AA men": 110, "20-39, everyone else": 140, "40+": 90}
    for group, count in groups.items():
        rows = _series(both_editions, locations=["Detroit HD"], measure="cases", age_group=group)
        assert _values(rows) == {(JURISDICTION, "cases"): count}, group


def test_transmission_is_its_own_condition_with_a_count_and_a_percent(both_editions: Engine) -> None:
    rows = _series(both_editions, condition="HIV transmission: sex with men", locations=["Michigan"])
    assert _values(rows) == {("Michigan", "cases"): 640, ("Michigan", "percent"): 64.0}


def test_a_2020_figure_says_mdhhs_left_the_year_out_of_its_trend(both_editions: Engine) -> None:
    rows = _series(both_editions, locations=["Michigan"], year=2020)
    assert _values(rows)[("Michigan", "cases")] == 800
    assert all("left 2020 out" in json.dumps(r) for r in rows)


def test_the_earlier_edition_answers_only_when_it_is_named(both_editions: Engine) -> None:
    plain = _series(both_editions, locations=["Detroit, Michigan"], source=None)
    assert {r["source_id"] for r in plain} == {NEW}
    named = _series(both_editions, locations=["Detroit"], source=OLD, measure="cases")
    assert {r["source_id"] for r in named} == {OLD} and _values(named) == {("Detroit", "cases"): 680}


def test_a_named_source_answers_with_the_condition_asked_and_names_its_others(both_editions: Engine) -> None:
    out = json.dumps(
        tools.get_series(
            both_editions.registry, both_editions, condition="HIV", locations=["Michigan"], year_start=2024, year_end=2024, source_id=NEW, fmt="json"
        )
    )  # fmt: skip
    assert "ask for 'HIV transmission' to see them" in out  # said, not returned
    assert len(_series(both_editions, locations=["Michigan"])) == 2


def test_get_rate_names_mdhhs_own_rate_where_census_has_no_population(both_editions: Engine) -> None:
    got = analysis.get_rate(
        both_editions.registry,
        both_editions,
        condition="HIV",
        year=2024,
        locations=["Detroit LHD"],
        source_id=NEW,
        fmt="json",
    )
    assert isinstance(got, dict)
    # The count's row stands, with why it has no rate; MDHHS's own is said beside it.
    (row,) = [dict(zip(got["columns"], r, strict=True)) for r in got["rows"]]
    assert (row["location"], row["cases"], row["rate_per_100k"]) == (JURISDICTION, 360, None)
    (own,) = [n for n in got["notes"] if "publisher's own rate, where none was" in n.lower()]
    assert f"{JURISDICTION}, 2024: 45 " in own and "not worked out here" in own


def test_race_groups_are_compared_with_mdhhs_own_rates(both_editions: Engine) -> None:
    got = analysis.compare_rates(
        both_editions.registry, both_editions, condition="HIV", location="Michigan", year=2024, group_by="race", group="Black/AA",
        other_group="White", source_id=NEW, fmt="json",
    )  # fmt: skip
    assert isinstance(got, dict)
    ratio = next(r for r in got["rows"] if str(r[0]).startswith("ratio"))
    assert any(isinstance(v, float) and v == pytest.approx(35.7 / 3.8, abs=0.01) for v in ratio)


@pytest.mark.parametrize(
    "question",
    [
        "How many new HIV diagnoses were there in Detroit in 2024, and in which age groups?",
        "HIV rates in Michigan by local health department",
        "new HIV diagnoses among men who have sex with men in Michigan",
    ],
)
def test_michigan_hiv_questions_are_sent_here(both_editions: Engine, question: str) -> None:
    out = tools.suggest_datasets(both_editions.registry, question, engine=both_editions, fmt="json")
    assert isinstance(out, dict)
    can = {r[0]: r[1] for r in out["rows"]}
    assert can[NEW] == "yes" and can.get(OLD) != "yes"


def test_the_series_left_out_say_how_to_ask_for_them(both_editions: Engine) -> None:
    hints = tools.gated_hints(both_editions.registry, "HIV", NEW)
    assert any("ask for 'HIV men who have sex with men' to see them" in h for h in hints)
    (narrower,) = tools.gated_hints(both_editions.registry, "HIV: men who have sex with men", NEW)
    assert "ask for 'HIV: young Black men who have sex with men' to see them" in narrower
    # One line for each question to ask, so the many transmission series never crowd out the other groups.
    out = tools.get_series(
        both_editions.registry, both_editions, condition="HIV", locations=["Michigan"], source_id=NEW, fmt="json"
    )  # fmt: skip
    (said,) = [n for n in out["notes"] if n.startswith("Also served, and shown only when asked for")]  # type: ignore[index]
    asked = re.findall(r"ask for '([^']+)'", said)
    assert len(asked) == len(set(asked)) == len(hints)
    for group in ("men who have sex with men", "people who inject drugs", "foreign born", "prison"):
        assert any(group in a.lower() for a in asked), (group, asked)


def test_a_measure_only_the_groups_have_is_answered_with_them(both_editions: Engine) -> None:
    def named(source: str, condition: str, measure: str | None) -> list[str]:
        return [
            s.condition
            for _ds, s in tools.series_for(
                both_editions.registry, condition, source_id=source, measure=measure
            )
        ]

    # MDHHS prints a percent only for a part of all diagnoses, so those series are what was asked for.
    percents = named(NEW, "HIV", "percent")
    assert "HIV transmission: sex with men" in percents and "HIV" not in percents
    assert named(NEW, "HIV", "rate") == ["HIV"]
    rows = _series(both_editions, locations=["Michigan"], measure="percent")
    assert {r["measure"] for r in rows} == {"percent"}
    assert set(named(NEW, "HIV transmission: sex with men", None)) == {"HIV transmission: sex with men"}


def test_every_race_group_an_answer_lists_can_be_asked_for_as_listed(both_editions: Engine) -> None:
    """MDHHS's groups leave Latino people out of White and Black/AA (its footnote), so plain "White" isn't read as
    one of them; the words the answer lists instead are."""
    asked = {
        "non-Hispanic White": 280,
        "non-Hispanic Black/AA": 500,
        "Latino": 140,
        "non-Hispanic Multi/other": 80,
    }
    for group, count in asked.items():
        rows = _series(both_editions, locations=["Michigan"], measure="cases", race_ethnicity=group)
        assert _values(rows) == {("Michigan", "cases"): count}, group
    plain = _series(both_editions, locations=["Michigan"], measure="cases", race_ethnicity="White")
    assert [r["condition"] for r in plain] == [
        "New HIV diagnoses (MDHHS, 2016-2025 edition)"
    ]  # everyone, and says so
    out = tools.get_series(
        both_editions.registry, both_editions, condition="HIV", locations=["Michigan"], source_id=NEW,
        race_ethnicity="White", fmt="json",
    )  # fmt: skip
    assert "NOT EXACTLY WHAT WAS ASKED" in json.dumps(out) and "non-Hispanic White" in json.dumps(out)
