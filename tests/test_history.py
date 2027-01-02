"""Dated reads of a dashboard the publisher overwrites (catalog `history`): what is stored, what is never stored,
and what answers read. Synthetic records and pages only; every store is a temporary folder and nothing is fetched."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from health_data_registry import analysis, derived_marts, history, private, tools
from health_data_registry.isolation import Isolation
from health_data_registry.private_fill import PersistedPace, fill
from health_data_registry.query import Engine, QueryRefused
from health_data_registry.registry import (
    Dataset,
    History,
    Registry,
    RegistryError,
    _check_history_key,
)
from health_data_registry.store import RawFetch
from tests.tableau_helpers import as_synthetic, boot, col, pane, raw

ROOT = Path(__file__).resolve().parents[1]
ED, COVID, MEASLES = "detroit_dhd_resp_ed_weekly", "detroit_dhd_covid_archive_daily", "mdhhs_measles_county"
MEASLES_READS = {
    MEASLES: 7,
    "mdhhs_measles_breakdowns": 7,
    "mdhhs_measles_county_status": 7,
    "mdhhs_measles_state": 7,
    "mdhhs_measles_weekly": 7,
}
DATED = {
    **MEASLES_READS,
    COVID: 7,
    "detroit_dhd_covid_deaths_daily": 7,
    "detroit_dhd_covid_demographics": 7,
    "detroit_dhd_epi_annual": 7,
    "detroit_dhd_epi_demographics": 28,
    "detroit_dhd_hiv_annual": 7,
    ED: 7,
    "mdhhs_house_district_immunization": 30,
    "mdhhs_senate_district_immunization": 30,
    "detroit_dhd_resp_ed_demographics": 7,
    "detroit_dhd_resp_immunization": 7,
}


def week(ending: str, share: str, diagnosis: str = "COVID") -> dict[str, Any]:
    return {"view": "Illness", "worksheet": "Diagnoses by Week", "Diagnosis1": diagnosis,
            "WeekEnding Date": f"{ending} 00:00:00", "SUM(Percent)": share}  # fmt: skip


def county(name: str, total: int, year: str = "2026") -> dict[str, Any]:
    return {"view": "Outbreaks", "worksheet": "Outbreak map", "Year (str)": year, "County (alias)": name,
            "SUM(County case count) (alias)": str(total), "SUM(Outbreak case count) (alias)": "0"}  # fmt: skip


def earlier_county(name: str, total: int) -> dict[str, Any]:
    """A record of the dashboard MDHHS replaced, which stated no year."""
    return {"view": "CaseMap", "worksheet": "Case By Cty Map", "County (alias)": name,
            "c_Case Indicator (alias)": "Cases", "SUM(c_Total Cases Reported) (alias)": str(total),
            "SUM(c_Outbreak Cases) (alias)": "0"}  # fmt: skip


def blocked(reg: Registry) -> Registry:
    """The measles source marked blocked, as a dashboard that sends nothing is."""
    ds = reg.get(MEASLES)
    rule = ds.entry.history
    assert rule is not None
    entry = ds.entry.model_copy(update={"history": rule.model_copy(update={"blocked": "sends no data"})})
    return dataclasses.replace(reg, datasets={**reg.datasets, MEASLES: dataclasses.replace(ds, entry=entry)})


def fetched(day: str) -> list[RawFetch]:
    f = raw("https://codtableau.detroitmi.gov/x", f"answer of {day}".encode())
    return [
        dataclasses.replace(f, retrieved_at=datetime.fromisoformat(f"{day}T09:00:00").replace(tzinfo=UTC))
    ]


def store(lake: Path, reg: Registry, dataset: str, day: str, records: list[dict[str, Any]]) -> int:
    return private.write_history(lake, reg.get(dataset), records, fetched(day))


def served(lake: Path, reg: Registry, dataset: str) -> private.PrivateRows:
    got = private.read_rows(lake, reg.get(dataset))
    assert got is not None
    return got


def files(lake: Path) -> dict[str, bytes]:
    return {str(p.relative_to(lake)): p.read_bytes() for p in lake.rglob("*") if p.is_file()}


# ------------------------------------------------------------------------------------------------ the catalog


def test_the_dashboards_keep_dated_reads_privately_on_their_declared_schedule(
    catalogue: Registry,
) -> None:
    reg = catalogue
    # Report files found by link text keep dated reads too (tests/test_mdhhs_immunization.py).
    dashboards = [d for d in reg if d.entry.history is not None and not history.of_report_files(d.entry)]
    got = {d.id: d.entry.history.read_every_days for d in dashboards if d.entry.history is not None}
    assert got == DATED
    assert [d.id for d in dashboards if d.entry.history is not None and d.entry.history.blocked] == []
    for ds_id in DATED:
        e = reg.get(ds_id).entry
        assert e.tier == "private" and e.private_store == "records" and e.hosting == "private"
        assert not private.keeps_raw(reg.get(ds_id))
        names = reg.get(ds_id).contract.column_names
        assert {"read_date", "revised_after"} <= names
        said = " ".join(private.notes(reg.get(ds_id)))
        assert "Licence:" in said and "never published" in said


def test_history_needs_a_private_store_of_records(catalogue: Registry) -> None:
    reg = catalogue
    entry = reg.get("idweek_abstracts").entry
    with pytest.raises(ValueError, match="private_store: records"):
        type(entry).model_validate(
            {**entry.model_dump(), "history": {"read_every_days": 1, "key": ["a"], "keep": "every_read"}}
        )


# ------------------------------------------------------------------------------------------------ what is served


def test_a_week_that_drops_off_stays_and_a_revised_week_shows_the_newest(
    catalogue: Registry, tmp_path: Path
) -> None:
    reg = catalogue
    assert (
        store(tmp_path, reg, ED, "2026-12-07", [week("2026-11-21", "0.001"), week("2026-11-28", "0.002")])
        == 2
    )
    first = files(tmp_path)
    assert (
        store(tmp_path, reg, ED, "2026-12-14", [week("2026-11-28", "0.0025"), week("2026-12-05", "0.003")])
        == 2
    )
    # A later read never rewrites an earlier one.
    assert all(files(tmp_path)[name] == body for name, body in first.items())
    got = served(tmp_path, reg, ED)
    by_week = {r["WeekEnding Date"][:10]: r for r in got.rows}
    assert {
        k: (v["SUM(Percent)"], v["hdr_read_date"], v["hdr_revised_after"]) for k, v in by_week.items()
    } == {
        "2026-11-21": ("0.001", "2026-12-07", None),
        "2026-11-28": ("0.0025", "2026-12-14", "2026-12-07"),
        "2026-12-05": ("0.003", "2026-12-14", None),
    }
    said = " ".join(got.history_notes)
    assert "1 row come from an earlier read" in said and "revised 1 row between reads" in said


def test_an_unchanged_read_is_recorded_as_checked_and_not_stored_again(
    catalogue: Registry, tmp_path: Path
) -> None:
    reg = catalogue
    rows = [week("2026-11-28", "0.002"), week("2026-11-28", "0.004", "RSV")]
    store(tmp_path, reg, ED, "2026-12-07", rows)
    data = {k: v for k, v in files(tmp_path).items() if k.endswith(".jsonl")}
    assert store(tmp_path, reg, ED, "2026-12-14", list(reversed(rows))) == 0  # the same rows in another order
    assert {k: v for k, v in files(tmp_path).items() if k.endswith(".jsonl")} == data
    reads, manifests, _ = private.history_reads(private.area(tmp_path, ED), reg.get(ED))
    assert [m["checked"] for m in manifests] == [["2026-12-14"]]
    assert history.last_checked(reads) == "2026-12-14"
    assert "unchanged since 2026-12-07" in " ".join(served(tmp_path, reg, ED).history_notes)


def test_a_value_that_goes_back_is_stored_again(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    for day, share in (("2026-12-01", "0.1"), ("2026-12-08", "0.2"), ("2026-12-15", "0.1")):
        assert store(tmp_path, reg, ED, day, [week("2026-11-28", share)]) == 1
    (row,) = served(tmp_path, reg, ED).rows
    assert (row["SUM(Percent)"], row["hdr_revised_after"]) == ("0.1", "2026-12-08")


def test_a_falling_measles_total_is_two_dated_observations(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    store(tmp_path, reg, MEASLES, "2026-12-01", [county("Wayne", 9), county("Kent", 1)])
    # 2026-12-02 was missed; the next read finds Wayne revised down.
    store(tmp_path, reg, MEASLES, "2026-12-03", [county("Wayne", 7), county("Kent", 1)])
    got = [
        (
            r["County (alias)"],
            r["hdr_read_date"],
            r["SUM(County case count) (alias)"],
            r["hdr_revised_after"],
        )
        for r in served(tmp_path, reg, MEASLES).rows
    ]
    assert sorted(got) == [
        ("Kent", "2026-12-01", "1", None),
        ("Kent", "2026-12-03", "1", None),
        ("Wayne", "2026-12-01", "9", None),
        ("Wayne", "2026-12-03", "7", "2026-12-01"),
    ]


def test_two_changed_reads_on_one_day_are_one_observation() -> None:
    rule = History(read_every_days=1, key=["c"], keep="every_read")
    reads = [
        history.Read("2026-12-01", [{"c": "a", "n": "1"}]),
        history.Read("2026-12-01", [{"c": "a", "n": "2"}]),
    ]
    assert [r["n"] for r in history.serve(rule, reads).rows] == ["2"]


def test_a_table_replaced_whole_serves_only_the_newest_read() -> None:
    rule = History(read_every_days=7, key=["g"], keep="latest_read")
    reads = [
        history.Read("2026-12-01", [{"g": "old label", "n": "3"}, {"g": "all", "n": "9"}]),
        history.Read("2026-12-08", [{"g": "new label", "n": "3"}, {"g": "all", "n": "10"}]),
    ]
    got = {r["g"]: (r["n"], r["hdr_revised_after"]) for r in history.serve(rule, reads).rows}
    assert got == {"new label": ("3", None), "all": ("10", "2026-12-01")}


def test_rows_sharing_a_key_are_never_lost() -> None:
    rule = History(read_every_days=7, key=["g"], keep="latest_of_each")
    reads = [history.Read("2026-12-01", [{"g": "a", "n": "1"}, {"g": "a", "n": "2"}])]
    assert sorted(r["n"] for r in history.serve(rule, reads).rows) == ["1", "2"]


def test_a_read_is_due_after_its_days_so_a_missed_one_is_made_up() -> None:
    weekly = History(read_every_days=7, key=["g"], keep="latest_of_each")
    assert history.is_due(weekly, None, date(2026, 12, 23))
    assert not history.is_due(weekly, "2026-12-17", date(2026, 12, 23))
    assert history.is_due(weekly, "2026-12-16", date(2026, 12, 23))
    assert history.is_due(weekly, "2026-12-01", date(2026, 12, 23))


def test_an_old_copy_is_said_in_provenance_and_never_in_an_answer(
    catalogue: Registry, tmp_path: Path
) -> None:
    reg = catalogue
    store(tmp_path, reg, ED, "2026-01-05", [week("2025-12-27", "0.1")])
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    answer = str(tools.get_series(reg, eng, condition="COVID", source_id=ED, fmt="json"))
    assert "last checked on" not in answer and "hasn't been checked" not in answer
    assert "last checked on 2026-01-05" in str(tools.get_provenance(reg, eng, source_id=ED, fmt="json"))


def test_revised_after_is_the_last_date_the_earlier_figure_was_seen(
    catalogue: Registry, tmp_path: Path
) -> None:
    reg = catalogue
    for read_on, share in (("2026-01-01", "0.5"), ("2026-01-08", "0.5"), ("2026-01-15", "0.6")):
        store(tmp_path, reg, ED, read_on, [week("2025-12-27", share)])
    (row,) = served(tmp_path, reg, ED).rows
    assert (row["hdr_read_date"], row["hdr_revised_after"]) == ("2026-01-15", "2026-01-08")


def test_a_partly_empty_read_stores_nothing_and_keeps_the_earlier_one(
    catalogue: Registry, tmp_path: Path
) -> None:
    reg = catalogue
    counties = [county(f"County {i:02d}", 1) for i in range(83)]
    store(tmp_path, reg, MEASLES, "2026-12-01", counties)
    first = files(tmp_path)
    with pytest.raises(private.PrivateRefused, match="has 2 rows, and 83"):
        store(tmp_path, reg, MEASLES, "2026-12-02", counties[:2])
    assert files(tmp_path) == first
    # A rolling dashboard may show fewer weeks (the dropped ones stay), but never lose a whole worksheet.
    store(tmp_path, reg, ED, "2026-12-07", [week("2026-11-21", "0.1"), week("2026-11-28", "0.2")])
    assert store(tmp_path, reg, ED, "2026-12-14", [week("2026-11-28", "0.2")]) == 1
    with pytest.raises(private.PrivateRefused, match="has 0 rows"):
        store(tmp_path, reg, ED, "2026-12-21", [{**week("2026-11-28", "0.2"), "worksheet": "Another"}])


def test_a_read_that_fails_a_data_check_on_its_own_is_reported(catalogue: Registry) -> None:
    from health_data_registry.private_fill import checked

    ds = catalogue.get(COVID)
    unflagged = {**day("2021-01-05", None), "AGG(Confirmed & Probable Case Count) flag": None}
    failed: list[str] = []
    assert checked(ds, [unflagged], fetched("2026-12-07"), failed) is None
    assert any("data check" in said for said in failed)


def test_a_history_key_names_a_field_the_contract_reads(catalogue: Registry) -> None:
    ds = catalogue.get(ED)
    rule = ds.entry.history
    assert rule is not None
    for key, why in ((["WeekEnding Date typo"], "no contract column"), (["view", "view"], "twice"),
                     (["hdr_read_date"], "no contract column")):  # fmt: skip
        entry = ds.entry.model_copy(update={"history": rule.model_copy(update={"key": key})})
        with pytest.raises(RegistryError, match=why):
            _check_history_key(entry, ds.contract)


def test_a_new_contract_version_keeps_the_earlier_reads(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    store(tmp_path, reg, ED, "2026-12-07", [week("2026-11-28", "0.002")])
    ds = reg.get(ED)
    later = dataclasses.replace(ds, contract=dataclasses.replace(ds.contract, version="9.0.0"))
    got = private.read_rows(tmp_path, later)
    assert got is not None and len(got.rows) == 1 and not got.skipped


def test_an_empty_read_and_an_undeclared_field_are_refused(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    with pytest.raises(private.PrivateRefused, match="no rows"):
        store(tmp_path, reg, ED, "2026-12-07", [])
    with pytest.raises(private.PrivateRefused, match="never stored"):
        store(tmp_path, reg, ED, "2026-12-07", [{**week("2026-11-28", "0.1"), "street address": "1 Main St"}])
    assert not files(tmp_path)


# ------------------------------------------------------------------------------------------------ never stored


NOT_SHOWN = 987654321  # a made-up number that must reach no stored file


def covid_answer() -> bytes:
    sheet = {
        "vizDataColumns": [
            col("Confirmed & Probably Disease Date", "date", [0], [0]),
            col("Case Status", "cstring", [0], [1]),
            col("AGG(Confirmed & Probable Case Count)", "integer", [0], [2]),
            col("AGG(Tooltip Number of Records)", "cstring", [0], [3]),
        ],
        "paneColumnsList": [pane(([0, 1], []), ([], [2, 2]), ([0, 1], []), ([], [3, 4]))],
    }
    data = {"date": ["2021-01-04 00:00:00", "2021-01-05 00:00:00"], "integer": [20, NOT_SHOWN],
            "cstring": ["x", "y", "Confirmed", "20", "<16"]}  # fmt: skip
    return boot({"Epi Curve Cases by Combined": sheet}, data)


def test_a_made_up_number_not_shown_reaches_no_stored_file(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    body = covid_answer()
    assert str(NOT_SHOWN).encode() in body  # the made-up number is in the input
    ds = as_synthetic(reg.get(COVID), body)
    summary = fill(tmp_path, ds, lambda url: raw(url, body), hold_host=False, sleep=lambda s: None)
    assert summary.failed is None and summary.rows == 2
    stored = files(tmp_path)
    assert stored and not any(str(NOT_SHOWN).encode() in content for content in stored.values())
    assert not any("/raw/" in name for name in stored)
    records = [
        json.loads(line) for name, c in stored.items() if name.endswith(".jsonl") for line in c.splitlines()
    ]
    assert [r["AGG(Confirmed & Probable Case Count) flag"] for r in records if "2021-01-05" in str(r)] == [
        "<16"
    ]
    (manifest,) = [json.loads(c) for name, c in stored.items() if name.endswith(".manifest.json")]
    assert manifest["pages"][0]["sha256"] == raw("u", body).sha256


def test_a_read_that_is_not_due_fetches_nothing(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    body = covid_answer()
    ds = as_synthetic(reg.get(COVID), body)
    asked: list[str] = []

    def get(url: str) -> RawFetch:
        asked.append(url)
        return dataclasses.replace(raw(url, body), retrieved_at=datetime.now(UTC))

    fill(tmp_path, ds, get, hold_host=False, if_due=True, sleep=lambda s: None)
    again = fill(tmp_path, ds, get, hold_host=False, if_due=True, sleep=lambda s: None)
    assert len(asked) == 1 and again.not_due == datetime.now(UTC).date().isoformat()


def test_a_getter_bound_to_a_source_keeps_the_persisted_pace(tmp_path: Path) -> None:
    now = [1000.0]
    slept: list[float] = []

    def sleep(seconds: float) -> None:
        slept.append(seconds)
        now[0] += seconds

    class Getter:
        def for_source(self, source: Any) -> Any:
            return lambda url: raw(url, b"x")

    paced = PersistedPace(Getter(), tmp_path, 10.0, clock=lambda: now[0], sleep=sleep)  # type: ignore[arg-type]
    bound = paced.for_source(None)
    bound("https://dash.example.gov/a")
    bound("https://dash.example.gov/b")
    assert slept == [10.0]


# ------------------------------------------------------------------------------------------------ answers


def engine(reg: Registry, lake: Path, **kw: Any) -> Engine:
    return Engine(registry=reg, lake=lake, hub=None, **kw)


def test_get_series_reads_each_measles_year_from_its_newest_read(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    counties = [county(f"County {i:02d}", 1 if i else 9) for i in range(83)]
    last_year = [county(f"County {i:02d}", 2, "2025") for i in range(83)]
    store(tmp_path, reg, MEASLES, "2026-12-01", [*counties, *last_year])
    store(tmp_path, reg, MEASLES, "2026-12-03", [county("County 00", 7), *counties[1:], *last_year])
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    out = tools.get_series(
        reg, eng, condition="measles", source_id=MEASLES, locations=["County 00"], fmt="json"
    )
    cases = [
        (r[1], r[2]) for r in out["rows"] if r[out["columns"].index("condition")].startswith("Confirmed")
    ]
    assert cases == [(2025, 2), (2026, 7)]  # one figure a year, never the reads or the years added
    kept = eng.query_sql(
        "SELECT total_cases FROM mdhhs_measles_county WHERE county = 'County 00' AND year = 2026"
    )
    assert sorted(r[0] for r in kept["rows"]) == [7, 9]  # the earlier read stays as it was
    m = eng.manifest(MEASLES)
    assert m.origin == "private" and any("2 dated reads" in n for n in m.notes)


def test_reads_of_the_replaced_dashboard_are_kept_with_no_year(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    store(tmp_path, reg, MEASLES, "2026-12-01", [earlier_county(f"County {i:02d}", 3) for i in range(83)])
    first = files(tmp_path)
    # The new dashboard's worksheet is another one: the old one's rows are not missing from it.
    store(tmp_path, reg, MEASLES, "2026-12-27", [county(f"County {i:02d}", 4) for i in range(83)])
    assert all(files(tmp_path)[name] == body for name, body in first.items())
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    rows = eng.query_sql(
        "SELECT year, total_cases FROM mdhhs_measles_county WHERE county = 'County 00' ORDER BY ALL"
    )["rows"]
    assert rows == [[2026, 4], [None, 3]]
    out = tools.get_series(
        reg, eng, condition="measles", source_id=MEASLES, locations=["County 00"], fmt="json"
    )
    assert {r[1] for r in out["rows"]} == {2026}  # a figure with no year is in no year's series


def test_get_series_keeps_a_dropped_week(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    store(tmp_path, reg, ED, "2026-12-07", [week("2026-11-21", "0.001")])
    store(tmp_path, reg, ED, "2026-12-14", [week("2026-11-28", "0.002")])
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    out = tools.get_series(reg, eng, condition="COVID", source_id=ED, fmt="json")
    assert [str(r[1]) for r in out["rows"]] == ["2026-11-21", "2026-11-28"]


def test_with_no_store_to_read_the_dashboard_is_read_live(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    body = covid_answer()
    ds = as_synthetic(reg.get(COVID), body)
    patched = dataclasses.replace(reg, datasets={**reg.datasets, COVID: ds})
    eng = engine(patched, tmp_path, fetch_at_run_time=True)
    eng.getter = lambda url: raw(url, body)
    m = eng.manifest(COVID)
    assert m.origin == "publisher" and any("without earlier reads" in n for n in m.notes)
    assert not any("couldn't be read" in n for n in m.notes)
    assert not files(tmp_path)


def live_covid(reg: Registry, lake: Path) -> tuple[Engine, list[str]]:
    """An engine that may read the synthetic COVID dashboard live, and the addresses it asked for."""
    body = covid_answer()
    patched = dataclasses.replace(reg, datasets={**reg.datasets, COVID: as_synthetic(reg.get(COVID), body)})
    eng = engine(patched, lake, fetch_at_run_time=True)
    asked: list[str] = []
    eng.getter = lambda url: (asked.append(url), raw(url, body))[1]
    return eng, asked


@pytest.mark.parametrize("code", ["hub_token_refused", "hub_not_private"])
def test_a_refused_store_is_logged_and_never_read_live(
    catalogue: Registry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: str,
) -> None:
    def refuse(lake: Path, ds: Dataset, **kw: Any) -> None:
        raise private.PrivateRefused(code, "owner/some-dataset refused the token")

    monkeypatch.setattr(private, "read_rows", refuse)
    eng, asked = live_covid(catalogue, tmp_path)
    with pytest.raises(QueryRefused) as refused:
        eng.manifest(COVID)
    assert refused.value.code in {"private_store_token_refused", "private_store_refused"} and not asked
    (said,) = [r for r in caplog.records if r.name == "health_data_registry.ops"]
    assert said.levelname == "ERROR" and COVID in said.getMessage() and "owner/" not in said.getMessage()


def test_a_store_with_no_usable_read_is_read_live_not_answered_empty(
    catalogue: Registry, tmp_path: Path
) -> None:
    two_weeks(tmp_path, catalogue)
    (stored,) = private.area(tmp_path, COVID).glob("*.jsonl")
    stored.write_bytes(stored.read_bytes() + b"\n")
    assert private.read_rows(tmp_path, catalogue.get(COVID)) is None
    eng, asked = live_covid(catalogue, tmp_path)
    assert eng.manifest(COVID).origin == "publisher" and asked


def test_a_blocked_dashboard_is_never_read_live(catalogue: Registry, tmp_path: Path) -> None:
    eng = engine(blocked(catalogue), tmp_path, fetch_at_run_time=True)
    asked: list[str] = []
    eng.getter = lambda url: (asked.append(url), raw(url, b""))[1]
    with pytest.raises(QueryRefused, match="aren't available here"):
        eng.manifest(MEASLES)
    assert not asked


def test_a_running_server_reads_the_new_reads(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = catalogue
    store(tmp_path, reg, ED, "2026-12-07", [week("2026-11-21", "0.001")])
    eng = engine(reg, tmp_path, fetch_at_run_time=False)

    def weeks() -> list[str]:
        out = tools.get_series(reg, eng, condition="COVID", source_id=ED, fmt="json")
        return [str(r[1]) for r in out["rows"]]

    assert weeks() == ["2026-11-21"]
    store(tmp_path, reg, ED, "2026-12-14", [week("2026-11-28", "0.002")])
    assert weeks() == ["2026-11-21"]  # held as long as a downloaded copy is
    monkeypatch.setattr(private, "HUB_TTL_S", 0.0)
    assert weeks() == ["2026-11-21", "2026-11-28"]


def test_a_year_of_weeks_is_the_mmwr_year(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    # MMWR 2020 runs from 29 Dec 2019 to 2 Jan 2021.
    days = ("2019-12-28", "2019-12-29", "2020-12-31", "2021-01-02", "2021-01-03")
    store(tmp_path, reg, COVID, "2026-12-07", [day(d, 20) for d in days])
    eng = engine(reg, tmp_path, fetch_at_run_time=False)

    def weeks(year: int) -> list[str]:
        out = tools.get_series(
            reg, eng, condition="weekly COVID-19 cases", source_id=COVID, year_start=year, year_end=year,
            fmt="json",
        )  # fmt: skip
        return [str(r[1]) for r in out["rows"]]

    assert weeks(2019) == ["2019-12-28"]
    assert weeks(2020) == ["2020-01-04", "2021-01-02"]
    assert weeks(2021) == ["2021-01-09"]


def test_no_rate_is_promised_for_counts_the_rate_tools_refuse(catalogue: Registry) -> None:
    ds = catalogue.get(MEASLES)
    sem = ds.semantic
    running = sem.model_copy(
        update={
            "measures": [m.model_copy(update={"kind": "running_count"}) for m in sem.measures],
            "metrics": [m.model_copy(update={"aggregation": "sum"}) for m in sem.metrics],
        }
    )
    assert tools._count_series(dataclasses.replace(ds, semantic=running), ["measles"]) == []


def test_a_mart_is_built_when_the_reads_are_only_in_the_downloaded_copy(
    catalogue: Registry, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    two_weeks(tmp_path, catalogue)
    got = served(tmp_path, catalogue, COVID)
    for path in private.area(tmp_path, COVID).glob("*.jsonl"):
        path.unlink()
    monkeypatch.setattr(private, "read_rows", lambda lake, ds, **kw: got)
    assert derived_marts.materialize(tmp_path, catalogue, COVID) == ["detroit_covid19_weekly"]


# ------------------------------------------------------------------------------------------------ weekly and marts


DEATHS = "detroit_dhd_covid_deaths_daily"


def day(date_: str, cases: int | None) -> dict[str, Any]:
    return {
        "view": "TimelineCasesDashboard", "worksheet": "Epi Curve Cases by Combined",
        "Confirmed & Probably Disease Date": f"{date_} 00:00:00", "Case Status (alias)": "Confirmed",
        "AGG(Confirmed & Probable Case Count)": None if cases is None else str(cases),
        "AGG(Confirmed & Probable Case Count) flag": "<16" if cases is None else None,
    }  # fmt: skip


def two_weeks(lake: Path, reg: Registry) -> None:
    week_one = [day(f"2021-01-{d:02d}", None if d == 5 else 20) for d in range(3, 10)]
    store(lake, reg, COVID, "2026-12-07", [*week_one, day("2021-01-10", 30)])


def test_get_series_by_week_counts_the_days_with_no_number(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    two_weeks(tmp_path, reg)
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    out = tools.get_series(reg, eng, condition="weekly COVID-19 cases", source_id=COVID, fmt="json")
    first, second = out["rows"]
    assert (str(first[1]), first[2]) == ("2021-01-09", 120)
    assert "1 value with no number" in first[6] and "never as 0" in first[6]
    assert (str(second[1]), second[2]) == ("2021-01-16", 30)
    assert "lists 1 of its 7 days" in second[6]
    yearly = tools.get_series(reg, eng, condition="COVID-19", source_id=COVID, fmt="json")
    assert len(yearly["rows"]) == 8  # a question that doesn't say weekly still reads days
    said = analysis.get_trend(reg, eng, condition="weekly COVID-19 cases", location="Detroit", fmt="json")
    assert "get_series only" in json.dumps(said)


@pytest.mark.parametrize("asked", ["Wayne County, Michigan", "Wayne County, MI", "Wayne County", "Wayne"])
def test_a_measles_county_is_found_however_it_is_named(
    catalogue: Registry, tmp_path: Path, asked: str
) -> None:
    reg = catalogue
    counties = [county("Wayne", 9), *[county(f"County {i:02d}", 1) for i in range(82)]]
    store(tmp_path, reg, MEASLES, "2026-12-01", counties)
    store(tmp_path, reg, MEASLES, "2026-12-03", [county("Wayne", 7), *counties[1:]])
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    out = tools.get_series(reg, eng, condition="measles", source_id=MEASLES, locations=[asked], fmt="json")
    assert {(r[0], r[1], r[2]) for r in out["rows"]} == {("Wayne", 2026, 7), ("Wayne", 2026, 0)}


def test_query_sql_reads_the_weekly_totals_from_the_stored_reads(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    two_weeks(tmp_path, reg)
    store(tmp_path, reg, DEATHS, "2026-12-07", [{
        "view": "TimelineDeathsDashboard", "worksheet": "Epi Curve Deaths by Combined",
        **{f: v for f, v in zip(death_fields(reg), ("2021-01-04 00:00:00", "Confirmed", None, "<16"), strict=True)},
    }])  # fmt: skip
    eng = engine(reg, tmp_path, fetch_at_run_time=False)
    out = eng.query_sql(
        "SELECT measure, mmwr_week, total, days_without_number FROM detroit_covid19_weekly ORDER BY ALL"
    )
    assert out["rows"] == [["cases", 1, 120, 1], ["cases", 2, 30, 0], ["deaths", 1, None, 1]]
    assert any("never counted as 0" in c for c in out["caveats"])
    eng.isolation = (
        Isolation()
    )  # the hosted server's child builds the mart over the stored reads it is handed
    hosted = eng.query_sql(
        "SELECT measure, mmwr_week, total, days_without_number FROM detroit_covid19_weekly ORDER BY ALL"
    )
    assert hosted["rows"] == out["rows"]


def death_fields(reg: Registry) -> list[str]:
    stored = reg.get(DEATHS).contract.stored_columns
    by_column = {column: field for field, column in stored.items()}
    return [by_column[c] for c in ("death_date", "case_status", "deaths", "deaths_flag")]


def test_the_fill_job_saves_a_mart_naming_the_reads_it_came_from(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    counties = [county(f"County {i:02d}", 9) for i in range(83)]
    store(tmp_path, reg, MEASLES, "2026-12-01", counties)
    store(tmp_path, reg, MEASLES, "2026-12-03", [county("County 00", 7), *counties[1:]])
    assert derived_marts.materialize(tmp_path, reg, MEASLES) == ["measles_county_read_changes"]
    folder = private.area(tmp_path, MEASLES) / "marts"
    manifest = json.loads((folder / "measles_county_read_changes.manifest.json").read_text())
    assert [r["read_date"] for r in manifest["reads"]] == ["2026-12-01", "2026-12-03"]
    rows = [json.loads(x) for x in (folder / "measles_county_read_changes.jsonl").read_text().splitlines()]
    assert manifest["rows"] == len(rows) == 166
    (fell,) = [r for r in rows if r["change_in_total_cases"] == -2]
    assert fell["change_meaning"].endswith("MDHHS does not say why")
    assert derived_marts.materialize(tmp_path, reg, MEASLES) == []  # nothing changed
    assert len(served(tmp_path, reg, MEASLES).rows) == 166  # the saved mart is never read as a dashboard read


def test_a_mart_over_two_sources_holds_each_store_s_own_rows(catalogue: Registry, tmp_path: Path) -> None:
    reg = catalogue
    two_weeks(tmp_path, reg)
    assert derived_marts.materialize(tmp_path, reg, COVID) == ["detroit_covid19_weekly"]
    path = private.area(tmp_path, COVID) / "marts" / "detroit_covid19_weekly.jsonl"
    rows = [json.loads(x) for x in path.read_text().splitlines()]
    assert [(r["measure"], r["week_end"], r["total"]) for r in rows] == [
        ("cases", "2021-01-09", 120),
        ("cases", "2021-01-16", 30),
    ]
